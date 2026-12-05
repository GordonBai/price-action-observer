"""Deterministic closed-bar rules. Thresholds are engineering heuristics, not Brooks algorithms."""
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import hashlib
import json
import math
from .analytics import LocalIndicators
from .timeframes import consecutive_daily, daily_session
from .advanced import AdvancedDetector
from .observations import ObservationDetector
from .structures import StructureDetector
from .explanations import ground_event, KNOWLEDGE_VERSION

ENGINE_VERSION = "0.8.0"


def valid_setup_geometry(direction, trigger, stop, target) -> bool:
    """Require finite positive prices ordered for a directional entry."""
    for value in (trigger, stop, target):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < math.inf:
            return False
    if direction == 'long':
        return stop < trigger < target
    if direction == 'short':
        return target < trigger < stop
    return False


def parse_time(value):
    dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError('time must have a timezone')
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class Bar:
    symbol: str
    timeframe: str
    time: str
    open: float
    high: float
    low: float
    close: float
    volume: float = 0
    source: str = 'manual'

    def __post_init__(self):
        object.__setattr__(self, 'time', parse_time(self.time).isoformat())
        for name in ('open', 'high', 'low', 'close', 'volume'):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f'{name} must be a finite number')
        if self.low <= 0 or self.high < max(self.open,self.low,self.close) or self.low > min(self.open,self.close) or self.volume < 0:
            raise ValueError('invalid OHLCV')
        if self.timeframe=='D':
            daily_session(parse_time(self.time))
        elif not isinstance(self.timeframe,str) or not self.timeframe.isdigit() or not 1 <= int(self.timeframe) <= 240:
            raise ValueError('expected D or 1..240 minute timeframe')
        if any(not isinstance(v,str) or not v or len(v)>100 for v in (self.symbol,self.source)):
            raise ValueError('invalid symbol/source')

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data,dict): raise ValueError('bar must be an object')
        if data.get('final',True) is not True: raise ValueError('only final closed bars accepted')
        keys=cls.__dataclass_fields__
        try: return cls(**{k:data[k] for k in keys if k in data})
        except TypeError as ex: raise ValueError('missing or invalid bar fields') from ex


@dataclass(frozen=True)
class Config:
    pivot_left: int = 2
    pivot_right: int = 2
    min_separation: int = 3
    tolerance_atr: float = .6
    min_rebound_atr: float = 1.0
    range_window: int = 20
    min_history: int = 5
    tick: float = .01
    setup_expiry: int = 20
    max_pattern_bars: int = 60

    def __post_init__(self):
        for name in ('pivot_left','pivot_right','min_separation','range_window','min_history','setup_expiry','max_pattern_bars'):
            if isinstance(getattr(self,name),bool) or not isinstance(getattr(self,name),int) or getattr(self,name)<1: raise ValueError(f'invalid {name}')
        for name in ('tolerance_atr','min_rebound_atr','tick'):
            v=getattr(self,name)
            if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or v<=0: raise ValueError(f'invalid {name}')


class Engine:
    def __init__(self,config=None):
        self.config=config or Config()
        self.config_hash=hashlib.sha256(json.dumps(asdict(self.config),sort_keys=True).encode()).hexdigest()[:12]
        self.stream=None
        self.last=None
        self.bars=[]
        self.pivots={'low':[],'high':[]}
        self.pending=[]
        self.projections=[]
        self.events=[]
        self._batch=[]
        self.total_bars=0
        self.gap_count=0
        self._range_latch=None
        self.advanced=AdvancedDetector(self.config)
        self.observations=ObservationDetector(self.config)
        self.structures=StructureDetector(self.config)
        self._detector_parents={}
        self.local_indicators=LocalIndicators(tick=self.config.tick)
        self.prior_session_state=None
        self.session_first_open=None
        self.overnight_gap_atr=None

    def _emit(self,family,status,direction,bar,anchors=None,evidence=None,**values):
        anchors=anchors or {}
        pro_evidence=values.pop('pro_evidence',None)
        con_evidence=values.pop('con_evidence',None)
        ev_list=list(evidence or [])
        if pro_evidence is None:
            pro_evidence=list(ev_list) if ev_list else [f'{family}:{status} ({direction}) 已在收盘后客观观察']
        if con_evidence is None:
            con_evidence=[f'工程近似规则 ({family}:{status})；同根内部路径未知且不预测胜率']
        raw=[self.stream,bar.time,family,status,direction,anchors,self.config_hash,ENGINE_VERSION]
        event={'id':hashlib.sha256(json.dumps(raw,sort_keys=True).encode()).hexdigest()[:20],
               'family':family,'status':status,'direction':direction,'observed_at':bar.time,
               'confirmed_at':bar.time if status in ('confirmed','reached','invalidated') else None,
               'anchors':anchors,'evidence':ev_list,'pro_evidence':list(pro_evidence),'con_evidence':list(con_evidence),'probability':None,
               'rule_version':'pa-lens/'+ENGINE_VERSION,'config_hash':self.config_hash,**values}
        words={'double_bottom':'双底','double_top':'双顶','range_breakout':'区间突破',
               'measured_move':'等幅投射','inside_bar':'内包K线','outside_bar':'外包K线',
               'data_gap':'行情缺口','session_reset':'会话重置',
               'spike_and_channel':'脉冲与通道','disappointment_follow_through':'突破跟随落空'}
        states={'candidate':'候选，尚未确认突破','confirmed':'结构收盘确认；不预测未来方向',
                'invalidated':'已失效','expired':'已过期','reached':'目标触及，不代表反转','observed':'已观察'}
        event['explanation']=f"{words.get(family,family)}：{states.get(status,status)}。"+'；'.join(event['evidence'])
        if bar.source.endswith(':accept_unknown'): event['data_quality']='DATA_QUALITY_UNKNOWN'
        if family in ('ema_gap','ema_first_return'):
            event['interpretation_role']='LOCAL_DIAGNOSTIC'
            event['indicator_origin']='local_ema20_not_primary'
            event['explanation']='[本地诊断，非主PA解读] '+event['explanation']
        ground_event(event)
        self.events.append(event)
        if len(self.events)>500: del self.events[:-500]
        self._batch.append(event)
        return event

    def _reset(self):
        self.bars=[]; self.pivots={'low':[],'high':[]};self.pending=[];self.projections=[];self._range_latch=None
        self.advanced=AdvancedDetector(self.config)
        self.observations=ObservationDetector(self.config)
        self.structures=StructureDetector(self.config)
        self._detector_parents={}
        self.local_indicators.reset_segment()

    def _atr(self):
        bars=self.bars[-15:]
        tr=[max(b.high-b.low,abs(b.high-bars[i-1].close),abs(b.low-bars[i-1].close)) if i else b.high-b.low for i,b in enumerate(bars)]
        return max(sum(tr)/len(tr),self.config.tick)

    def _effective_atr(self):
        if not self.bars:
            return self.prior_session_state['prior_atr'] if self.prior_session_state else None
        local_atr=self._atr()
        if len(self.bars)<5 and self.prior_session_state is not None:
            prior_atr=self.prior_session_state['prior_atr']
            weight=len(self.bars)/5.0
            return max(weight*local_atr+(1.0-weight)*prior_atr,self.config.tick)
        return local_atr

    def _context(self):
        if len(self.bars)<self.config.min_history:return 'warmup'
        bs=self.bars[-20:]
        path=sum(abs(b.close-a.close) for a,b in zip(bs,bs[1:]))
        displacement=bs[-1].close-bs[0].close
        efficiency=abs(displacement)/path if path else 0
        atr=self._atr()
        if efficiency>.55 and abs(displacement)>=1.5*atr:return 'trend_up' if displacement>0 else 'trend_down'
        return 'range_or_transition'

    def _market_cycle(self,ind=None,context=None):
        ind=ind or self.local_indicators.snapshot()
        context=context or self._context()
        atr_perc=ind.get('atr_percentile')
        vol_regime=ind.get('volatility_regime')
        ema_slope=ind.get('ema20_slope_atr')
        range_loc=ind.get('range_location_pct')
        rvol_20=ind.get('rvol_20')
        tod_rvol=ind.get('tod_rvol')
        range_zone=None
        if range_loc is not None:
            if range_loc>=2.0/3.0:range_zone='top_third'
            elif range_loc<=1.0/3.0:range_zone='bottom_third'
            else:range_zone='middle_third'
        prior_state=dict(self.prior_session_state) if self.prior_session_state else None
        eff_atr=self._effective_atr()
        if not self.bars:
            return {
                'phase':'warmup','always_in_lean':'neutral','efficiency_20':None,'displacement_atr':None,
                'ema20_slope_atr':ema_slope,'atr_percentile':atr_perc,'volatility_regime':vol_regime,
                'range_location_pct':range_loc,'range_zone':range_zone,'rvol_20':rvol_20,'tod_rvol':tod_rvol,
                'overnight_gap_atr':self.overnight_gap_atr,'prior_session_state':prior_state,
                'effective_atr':eff_atr,'order_environment':'AVOID_CHOP',
            }
        bs=self.bars[-20:]
        path=sum(abs(b.close-a.close) for a,b in zip(bs,bs[1:]))
        displacement=bs[-1].close-bs[0].close
        efficiency_20=abs(displacement)/path if path else 0.0
        atr=self._atr()
        displacement_atr=displacement/max(atr,self.config.tick)
        tight_box=False
        if len(bs)>=8:
            w8=bs[-8:]
            overlap8=sum(min(a.high,b.high)>max(a.low,b.low) for a,b in zip(w8,w8[1:]))/7.0
            width8=max(b.high for b in w8)-min(b.low for b in w8)
            tight_box=overlap8>=0.80 and width8<=2.5*atr and abs(displacement_atr)<1.5
        if len(self.bars)<self.config.min_history:
            phase='warmup'
        elif efficiency_20>=0.60 and abs(displacement_atr)>=2.5 and (
            ema_slope is None or abs(displacement_atr)>=3.0 or (ema_slope*displacement)>0
        ):
            phase='strong_trend_up' if displacement>0 else 'strong_trend_down'
        elif context in ('trend_up','trend_down') or (
            efficiency_20>=0.30 and abs(displacement_atr)>=2.0 and (ema_slope is None or (ema_slope*displacement)>0)
        ):
            phase='broad_channel_up' if displacement>0 else 'broad_channel_down'
        elif vol_regime=='HIGH_VOLATILITY':
            phase='high_volatility_transition'
        elif tight_box or (vol_regime=='COMPRESSED' and abs(displacement_atr)<1.5):
            phase='tight_range'
        else:
            phase='range_or_transition'
        ema_val=ind.get('ema20',{}).get('value')
        last_close=self.bars[-1].close
        if phase in ('strong_trend_up','broad_channel_up'):
            always_in_lean='bull'
        elif phase in ('strong_trend_down','broad_channel_down'):
            always_in_lean='bear'
        elif phase=='warmup':
            always_in_lean='neutral'
        elif (ema_val is not None and ema_slope is not None and abs(displacement_atr)>=1.5 and abs(ema_slope)>=0.35
              and ((displacement>0 and last_close>ema_val and ema_slope>0) or (displacement<0 and last_close<ema_val and ema_slope<0))):
            always_in_lean='bull' if displacement>0 else 'bear'
        else:
            always_in_lean='neutral'
        if phase in ('strong_trend_up','strong_trend_down'):
            order_environment='STOP_ORDER_FAVORED'
        elif phase in ('tight_range','warmup') or vol_regime=='COMPRESSED':
            order_environment='AVOID_CHOP'
        else:
            order_environment='LIMIT_BLSH_FAVORED'
        return {
            'phase':phase,'always_in_lean':always_in_lean,'efficiency_20':efficiency_20,
            'displacement_atr':displacement_atr,'ema20_slope_atr':ema_slope,'atr_percentile':atr_perc,
            'volatility_regime':vol_regime,'range_location_pct':range_loc,'range_zone':range_zone,
            'rvol_20':rvol_20,'tod_rvol':tod_rvol,'overnight_gap_atr':self.overnight_gap_atr,
            'prior_session_state':prior_state,'effective_atr':eff_atr,'order_environment':order_environment,
        }

    def update(self,bar):
        if not isinstance(bar,Bar):raise ValueError('expected Bar')
        key=(bar.symbol,bar.timeframe,bar.source)
        if self.stream is not None and key!=self.stream:raise ValueError('mixed stream; use separate Engine')
        if self.last:
            if parse_time(bar.time)<parse_time(self.last.time):raise ValueError('out-of-order bar')
            if bar.time==self.last.time:
                if bar==self.last:return []
                raise ValueError('bar revision rejected; rebuild explicitly')
        self._batch=[]
        self.stream=key
        if self.last is None:
            self.session_first_open=bar.open
        if self.last:
            old=parse_time(self.last.time);new=parse_time(bar.time)
            if bar.timeframe=='D':
                if not consecutive_daily(old,new):
                    self.gap_count+=1;self.prior_session_state=None;self.overnight_gap_atr=None;self.session_first_open=bar.open
                    self._reset();self._emit('data_gap','observed','neutral',bar,evidence=['Missing expected XNYS session; state reset without filling bars.'])
            elif old.astimezone(ZoneInfo('America/New_York')).date()!=new.astimezone(ZoneInfo('America/New_York')).date():
                if self.bars:
                    self.prior_session_state={
                        'prior_close':self.bars[-1].close,
                        'prior_high':max(b.high for b in self.bars),
                        'prior_low':min(b.low for b in self.bars),
                        'prior_atr':self._atr(),
                    }
                self._reset()
                self.session_first_open=bar.open
                self.overnight_gap_atr=(
                    (self.session_first_open-self.prior_session_state['prior_close'])/max(self.prior_session_state['prior_atr'],self.config.tick)
                ) if self.prior_session_state else None
                self._emit('session_reset','observed','neutral',bar,evidence=['跨交易所本地日期，重置形态；不跨日连线'])
            elif (new-old).total_seconds()!=int(bar.timeframe)*60:
                self.gap_count+=1;self.session_first_open=self.session_first_open or bar.open
                self._reset();self._emit('data_gap','observed','neutral',bar,evidence=['时间间隔不连续，重置形态；未补造价格'])
        self.last=bar;self.total_bars+=1;self.bars.append(bar)
        self.local_indicators.update(bar)
        i=len(self.bars)-1;c=self.config;atr=self._atr()
        if i:
            prev=self.bars[-2]
            if bar.high<prev.high and bar.low>prev.low:self._emit('inside_bar','observed','neutral',bar)
            if bar.high>prev.high and bar.low<prev.low:self._emit('outside_bar','observed','neutral',bar)
        # Previously generated targets may be touched now, never on their creation bar.
        for p in self.projections[:]:
            invalid = (p['direction']=='long' and bar.low<=p['stop']) or (p['direction']=='short' and bar.high>=p['stop'])
            if invalid:
                self._emit('measured_move','invalidated',p['direction'],bar,p['anchors'],['结构失效，停止跟踪此场景目标；同根路径未知时保守失效优先'],parent_id=p['id'],target=p['target'])
                self.projections.remove(p);continue
            if (p['direction']=='long' and bar.high>=p['target']) or (p['direction']=='short' and bar.low<=p['target']):
                self._emit('measured_move','reached',p['direction'],bar,p['anchors'],['目标触及不是反向入场依据'],target=p['target'],parent_id=p['id'])
                self.projections.remove(p)
        # Confirm a pivot only after all right-side bars have closed.
        idx=i-c.pivot_right
        if idx>=c.pivot_left:
            b=self.bars[idx];neighbors=self.bars[idx-c.pivot_left:idx]+self.bars[idx+1:i+1]
            for kind in ('low','high'):
                value=getattr(b,kind)
                match=all(value<getattr(n,kind) for n in neighbors) if kind=='low' else all(value>getattr(n,kind) for n in neighbors)
                if not match:continue
                pivot={'index':idx,'price':value,'time':b.time,'confirmed_at':bar.time}
                previous=self.pivots[kind][-1] if self.pivots[kind] else None
                self.pivots[kind].append(pivot)
                if previous and c.min_separation<=idx-previous['index']<=c.max_pattern_bars and abs(value-previous['price'])<=c.tolerance_atr*atr:
                    between=self.bars[previous['index']+1:idx]
                    neckline=max(x.high for x in between) if kind=='low' else min(x.low for x in between)
                    extreme=min(value,previous['price']) if kind=='low' else max(value,previous['price'])
                    height=abs(neckline-extreme)
                    if height<c.min_rebound_atr*atr:continue
                    direction='long' if kind=='low' else 'short';family='double_bottom' if kind=='low' else 'double_top'
                    anchors={'first_time':previous['time'],'first':previous['price'],'second_time':b.time,'second':value,'neckline':neckline,'height':height,'pivot_confirmed_at':bar.time}
                    span=bar.high-bar.low
                    close_pos=(bar.close-bar.low)/span if span>0 else 0.5
                    favorable=(bar.close>bar.open or close_pos>=0.6) if direction=='long' else (bar.close<bar.open or close_pos<=0.4)
                    ctx=self._context()
                    extra={}
                    pro_ev=[f'双{"底" if kind=="low" else "顶"}右侧摆动确认 (height={height:.4g}, ctx={ctx})']
                    con_ev=['尚未收盘突破颈线；可能演变为区间继续震荡或反向破位']
                    if favorable:
                        early_trigger=bar.high+c.tick if direction=='long' else bar.low-c.tick
                        early_stop=min(extreme,bar.low)-c.tick if direction=='long' else max(extreme,bar.high)+c.tick
                        early_risk=abs(early_trigger-early_stop)
                        target_neckline=neckline
                        target_mm=neckline+height if direction=='long' else neckline-height
                        rew_neck=(target_neckline-early_trigger) if direction=='long' else (early_trigger-target_neckline)
                        rew_mm=(target_mm-early_trigger) if direction=='long' else (early_trigger-target_mm)
                        rr_neckline=max(0.0,rew_neck)/early_risk if early_risk>0 else 0.0
                        rr_mm=max(0.0,rew_mm)/early_risk if early_risk>0 else 0.0
                        extra['early_entry_scenario']={
                            'trigger':early_trigger,'stop':early_stop,
                            'target_neckline':target_neckline,'target_mm':target_mm,
                            'rr_neckline':rr_neckline,'rr_mm':rr_mm,
                        }
                        pro_ev.append(f'确认K线顺向收盘 (early_rr_mm={rr_mm:.2f})')
                    else:
                        con_ev.append('确认K线收盘未顺向配合')
                    event=self._emit(family,'candidate',direction,bar,anchors,['摆动点已确认；容差为工程近似','颈线突破是严格版本，不覆盖所有Brooks双底/顶'],context=ctx,pro_evidence=pro_ev,con_evidence=con_ev,**extra)
                    self.pending.append({'family':family,'direction':direction,'anchors':anchors,'index':i,'id':event['id'],'extreme':extreme})
        for p in self.pending[:]:
            direction=p['direction'];long=direction=='long';neck=p['anchors']['neckline']
            if (long and bar.low<p['extreme']-c.tick) or (not long and bar.high>p['extreme']+c.tick):
                self._emit(p['family'],'invalidated',direction,bar,p['anchors'],['先触及结构失效位；保守取消'],parent_id=p['id']);self.pending.remove(p)
            elif i-p['index']>c.setup_expiry:
                self._emit(p['family'],'expired',direction,bar,p['anchors'],parent_id=p['id']);self.pending.remove(p)
            elif (long and bar.close>neck) or (not long and bar.close<neck):
                trigger=bar.high+c.tick if long else bar.low-c.tick
                stop=p['extreme']-c.tick if long else p['extreme']+c.tick
                height=p['anchors']['height']
                target=neck+height if long else neck-height
                risk=abs(trigger-stop)
                reward=target-trigger if direction=='long' else trigger-target
                ex_ante_rr=reward/risk if risk>0 else 0.0
                breakout_bar_stop=bar.low-c.tick if long else bar.high+c.tick
                breakout_bar_risk=abs(trigger-breakout_bar_stop)
                breakout_bar_rr=reward/breakout_bar_risk if breakout_bar_risk>0 else 0.0
                measured_move_from_breakout=trigger+height if long else trigger-height
                rr_warning='NEGATIVE_EX_ANTE_RR' if ex_ante_rr<1.0 else None
                ctx=self._context()
                pro_ev=[f'收盘越过颈线 ({neck:.4g}); breakout_bar_rr={breakout_bar_rr:.2f}']
                con_ev=['突破后仍存在回测颈线或假突破风险']
                if rr_warning:
                    con_ev.append(f'NEGATIVE_EX_ANTE_RR: ex_ante_rr={ex_ante_rr:.2f} < 1.0')
                else:
                    pro_ev.append(f'ex_ante_rr={ex_ante_rr:.2f} >= 1.0')
                event=self._emit(p['family'],'confirmed',direction,bar,p['anchors'],['收盘越过颈线；仅确认结构条件','投射是参考场景，不是价格必须到达的目标'],
                                 trigger=trigger,stop=stop,target=target,parent_id=p['id'],context=ctx,
                                 ex_ante_rr=ex_ante_rr,breakout_bar_stop=breakout_bar_stop,breakout_bar_rr=breakout_bar_rr,
                                 measured_move_from_breakout=measured_move_from_breakout,rr_warning=rr_warning,
                                 pro_evidence=pro_ev,con_evidence=con_ev)
                since_second=[b for b in self.bars if b.time>=p['anchors']['second_time']]
                touched=any(b.high>=target if long else b.low<=target for b in since_second)
                event['target_state_at_creation']='already_touched' if touched else 'pending'
                if touched:
                    event['evidence'].append('投射目标在确认前或本根已触及，不作为新增目标跟踪')
                    event['explanation']+='；投射目标已触及，不是新的预测目标。'
                else:self.projections.append(event)
                self.pending.remove(p)
        if i>=c.range_window:
            window=self.bars[-c.range_window-1:-1];hi=max(b.high for b in window);lo=min(b.low for b in window)
            # Restrict breakout reference to two-sided overlapping ranges, not every rolling high.
            displacement=abs(window[-1].close-window[0].close)
            overlap=sum(min(a.high,b.high)>max(a.low,b.low) for a,b in zip(window,window[1:]))/max(1,len(window)-1)
            direction='long' if bar.close>hi else 'short' if bar.close<lo else None
            if direction and overlap>=.6 and displacement<=.6*(hi-lo) and self._range_latch!=direction:
                anchors={'high':hi,'low':lo,'start':window[0].time,'end':window[-1].time,'type':'range_height'}
                target=hi+(hi-lo) if direction=='long' else lo-(hi-lo)
                trigger=bar.high+c.tick if direction=='long' else bar.low-c.tick
                stop=lo-c.tick if direction=='long' else hi+c.tick
                risk=abs(trigger-stop)
                reward=target-trigger if direction=='long' else trigger-target
                ex_ante_rr=reward/risk if risk>0 else 0.0
                rvol=self.local_indicators.snapshot()['rvol_20']
                volume_confirmed=(rvol>=1.2) if rvol is not None else None
                rr_warning='NEGATIVE_EX_ANTE_RR' if ex_ante_rr<1.0 else None
                ctx=self._context()
                pro_ev=['突破前区间已冻结；收盘站出边界']
                con_ev=['滚动区间为工程近似，可能假突破']
                if volume_confirmed is True:
                    pro_ev.append(f'RVOL={rvol:.2f} >= 1.2 放量确认')
                elif volume_confirmed is False:
                    con_ev.append(f'RVOL={rvol:.2f} < 1.2 未放量确认')
                if rr_warning:
                    con_ev.append(f'NEGATIVE_EX_ANTE_RR: ex_ante_rr={ex_ante_rr:.2f} < 1.0')
                else:
                    pro_ev.append(f'ex_ante_rr={ex_ante_rr:.2f} >= 1.0')
                event=self._emit('range_breakout','confirmed',direction,bar,anchors,['突破前区间已冻结；目标为区间高度投射','滚动区间是工程近似，可能假突破'],target=target,
                                 trigger=trigger,stop=stop,context=ctx,
                                 ex_ante_rr=ex_ante_rr,rvol=rvol,volume_confirmed=volume_confirmed,rr_warning=rr_warning,
                                 pro_evidence=pro_ev,con_evidence=con_ev)
                touched=bar.high>=target if direction=='long' else bar.low<=target
                event['target_state_at_creation']='already_touched' if touched else 'pending'
                if touched:
                    event['evidence'].append('投射目标在本根已触及，不作为新增目标跟踪')
                    event['explanation']+='；投射目标已触及，不是新的预测目标。'
                else:self.projections.append(event)
                self._range_latch=direction
            elif not direction:self._range_latch=None
        for a in self.advanced.update(bar,self._context(),atr)+self.observations.update(bar,self._context(),atr)+self.structures.update(bar,self._context(),atr):
            extras={k:v for k,v in a.items() if k not in ('id','family','status','direction','observed_at','confirmed_at','anchors','evidence','probability','rule_version','explanation')}
            if extras.get('parent_id'):
                extras['parent_id']=self._detector_parents.get(extras['parent_id'],extras['parent_id'])
            event=self._emit(a['family'],a['status'],a['direction'],bar,a['anchors'],a['evidence'],advanced_rule_version=a['rule_version'],**extras)
            event['explanation']=a['explanation']
            if a['family'] in ('three_push_wedge','failed_failure','opening_reversal','mtr_development','final_flag_development','spike_and_channel') and a['status']=='candidate':
                self._detector_parents[a['id']]=event['id']
                while len(self._detector_parents)>128:self._detector_parents.pop(next(iter(self._detector_parents)))
        if self._batch:
            regime = self.local_indicators.snapshot()['volatility_regime'] or 'unknown'
            for event in self._batch:
                event['volatility_regime'] = regime
        return list(self._batch)

    def snapshot(self):
        ind=self.local_indicators.snapshot()
        ctx=self._context()
        return {'schema':'pa-lens/snapshot-v1','stream':self.stream,'last_bar':asdict(self.last) if self.last else None,
                'bars_in_segment':len(self.bars),'total_bars':self.total_bars,'gap_count':self.gap_count,
                'local_indicators':{**ind,'atr_engine':{'value':self._atr() if self.bars else None,'effective_value':self._effective_atr(),'method':'mean_TR_last_15_first_range_tick_floor_not_Wilder','ready':len(self.bars)>=15}},
                'data_quality':'DATA_QUALITY_UNKNOWN' if self.last and self.last.source.endswith(':accept_unknown') else 'SOURCE_DEPENDENT',
                'context':ctx,'market_cycle':self._market_cycle(ind,ctx),'config':asdict(self.config),'config_hash':self.config_hash,
                'events':self.events[-100:],'recent_bars':[asdict(b) for b in self.bars[-120:]],
                'probability':None,'mode':'research_only','purpose':'pattern_observation_and_explanation',
                'knowledge_version':KNOWLEDGE_VERSION,'coverage':'partial_engineering_approximations'}


def project_equal_leg(a,b,c):
    """Manual frozen-anchor AB=CD projection; anchor selection is NOT automated."""
    if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or v<=0 for v in (a,b,c)):
        raise ValueError('anchors must be positive finite prices')
    target=c+(b-a)
    return {'type':'equal_leg','anchors':{'a':a,'b':b,'c':c},'target':target,
            'probability':None,'note':'人工指定锚点的等长腿投射；不是自动入场或必达目标'}
