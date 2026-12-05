'use strict';

window.threadWorkbench = (() => {
 const engineFrames = {'1m':'1','5m':'5','15m':'15','30m':'30','1h':'60','4h':'240','1D':'D'};
 const actions = {
  continue_plan:ui('继续持有'), wait_for_setup:ui('等待突破'), wait_for_evidence:ui('等待确认'),
  setup_confirmed:ui('突破确认'), setup_invalidated:ui('突破失效'), review_structure:ui('复核结构'),
  defer_governance_entry:ui('重大人事事件：暂缓入场'), review_governance_exit:ui('重大人事事件：复核离场'),
  hold_under_governance_review:ui('保持仓位并复核人事风险'), review_hard_stop:ui('复核既定止损'), needs_reconciliation:ui('价格口径待核对'),
  intraday_expired:ui('日内计划到期'), intraday_position_at_close:ui('到期，需人工复核'),
  thread_closed:ui('计划已关闭')
 };
 const caution = new Set(['defer_governance_entry','review_governance_exit','hold_under_governance_review','setup_invalidated','review_structure','review_hard_stop',
  'needs_reconciliation','intraday_position_at_close']);
 const levelNames = {active_stop:ui('已生效保护'),candidate_stop:ui('候选保护'),setup_invalidation:ui('突破失效')};
 const roleNames = {entry_confirmation:ui('突破确认'), structural_invalidation:ui('结构验证'),
  hard_stop:ui('保护位验证'), candidate_stop:ui('已确认摆点')};
 const newsEffects = {supports:ui('支持原计划'), challenges:ui('挑战原计划'), unchanged:ui('原计划不变'), unknown:ui('影响待核实')};
 const urgencyNames = {now:ui('立即关注'),background:ui('背景观察'),none:ui('无中断')};
 const reasons = {
  no_observation_at_cutoff:ui('该截点无记录'), absent:ui('该截点无记录'), no_evidence:ui('该截点无记录'),
  not_recorded:ui('该截点无记录'), stale_market_evidence:ui('已过时'), different_trading_day:ui('来自其他交易日'),
  outside_regular_session:ui('常规交易时段外'), overdue_closed_bar:ui('等待应到的闭合 K 线'),
  no_eligible_closed_bar:ui('缺少符合条件的已闭合 K 线'), previous_session_bar:ui('当前时段还未闭合'),
  newer_market_bucket_unavailable:ui('较新的周期尚无完整行情'), observation_precedes_active_plan_or_position:ui('观测早于计划或建仓'),
  market_price_basis_missing:ui('来源未声明价格口径'), market_price_basis_invalid:ui('来源口径缺少有效版本'),
  plan_price_basis_mismatch:ui('行情与计划的价格口径不同'), position_price_basis_mismatch:ui('行情与持仓的价格口径不同'),
  insufficient_inputs:ui('闭合 K 线输入不足'), missing_inputs:ui('闭合 K 线输入缺失'),
  no_model_response_at_cutoff:ui('截点未收到模型响应'), no_archived_model_at_cutoff:ui('截点无匹配模型归档'),
  decision_context_changed:ui('市场证据已变化'), market_evidence_expired:ui('模型引用的证据已过时'),
  hard_rule_priority:ui('硬风险规则优先'), timeout:ui('模型请求超时'), shadow_only:ui('影子运行'),
  event_kind_not_interrupting:ui('事件不触发此计划的打断策略'),
  thread_interruption_policy_met:ui('达到本计划的新闻打断条件'),
  intraday_setup_ended:ui('日内突破剧本已结束'), spread_threshold_unproven:ui('点差阈值缺少证据')
 };
 const price = value => value == null ? '—' : '$' + displayNumber(value);
 const reason = value => reasons[value] || value || ui('该截点无记录');
 const time = stamp => {
  if (!stamp) return '—';
  const value = nyTime(stamp);
  const seconds = value.second.replace(/(\.\d*?[1-9])0+$/, '$1');
  return value.date !== '—' ? value.date.slice(5) + ' ' + value.clock + ':' + seconds + ' ET' : '—';
 };
 const selectedBySymbol = new Map();
 const params = new URLSearchParams(location.search);
 let data = null, request = 0, loading = false, legacy = false, checkedThreads = false, threadsAvailable = false;
 let selected = null, evidenceFocus = null, pinnedBar = null, evidenceDirection = null;

 function threadName(thread) {
  if (!thread) return '';
  const horizon = {intraday:ui('日内'),weeks:ui('跨周'),days:ui('波段')}[thread.plan.holding_horizon];
  return [horizon, thread.thread_id].filter(Boolean).join(' ');
 }

 function selection() {
  return data?.threads.find(row => row.thread_id === selected);
 }

 function sharesChartMarket(row, chart) {
  return !!row && row.market_snapshot_id === chart.market_snapshot_id && row.market_tape === chart.market_tape;
 }

 function toggleWorkspace(active) {
  const already = $('thread-workbench').hidden === !active;
  $('workbench-toggle').hidden = !threadsAvailable;
  $('workbench-toggle').textContent = active ? ui('原始观察') : ui('交易计划');
  if (already) return;
  $('thread-workbench').hidden = !active;
  $('thread-timeline').hidden = !active;
  $('thread-chart-levels').hidden = !active;
  $('thread-chart-periods').hidden = !active;
  $('clear-focus').textContent = active ? ui('清除定位') : ui('返回最新快照');
  if (!active) {
   $('auto-control').hidden = false;
   $('streams').hidden = false;
   $('streams').setAttribute('aria-label', ui('行情流'));
  }
  $('chart-heading').textContent = active ? ui('价格走势') : ui('收盘 K 线');
  $('copilot-heading').textContent = active ? ui('计划详情') : ui('决策副驾简报 · Decision Brief');
  document.body.toggleAttribute('data-thread-workspace', active);
  if (active) {
   requestNumber++;
   resetDecision();
   snapshot = null;
   focusEvent = null;
   replayCutoff = null;
   chartData = null;
   $('decision-controls').hidden = true;
   $('replay-controls').hidden = true;
   $('thread-chart-slot').append($('market-chart'));
   $('thread-brief-slot').append($('copilot-section'));
  } else {
   $('legacy-native').after($('market-chart'), $('copilot-section'));
   $('chart').replaceChildren();
   $('chart-empty').hidden = false;
   $('chart-empty').textContent = ui('读取快照后显示已收盘 K 线');
   $('copilot-body').replaceChildren();
   chartData = null;
  }
 }

 function basicClock(part, stamp) {
  part.textContent = time(stamp);
  part.setAttribute('datetime', stamp || '');
 }

 function renderSummary() {
  const {market, chart} = data;
  const stream = $('streams');
  const symbolChoices = data.symbols.join('\0');
  if (stream.dataset.threadSymbols !== symbolChoices || ![...stream.options].some(option => option.value === data.symbol)) {
   stream.replaceChildren(...data.symbols.map(symbol => new Option(symbol, symbol)));
   stream.dataset.threadSymbols = symbolChoices;
  }
  stream.disabled = data.symbols.length < 2;
  stream.hidden = stream.disabled;
  $('auto-control').hidden = !!data.replay;
  stream.value = data.symbol;
  stream.setAttribute('aria-label', ui('交易计划标的'));
  $('hero-symbol').textContent = data.symbol;
  $('hero-context').textContent = 'XNYS / USD';
  $('hero-quote').hidden = false;
  $('hero-close-label').textContent = ui('最近收盘 · ') + chart.timeframe;
  $('hero-close').textContent = price(market.latest_close);
  $('hero-close').title = ui('收盘 ') + time(market.close_at);
  basicClock($('hero-time'), data.as_of);
  const status = $('status');
  status.textContent = data.synthetic ? ui('合成回放') : data.replay ? ui('历史回放') : ui('实时时钟');
  status.removeAttribute('data-tone');
  const visibility = {synthetic:ui('模拟可见时间'),historical_reconstruction:ui('按收盘重建'),
   observed:ui('已记录实际接收'),historical_import:ui('历史导入')};
  const histories = market.visibility.map(item => visibility[item] || item).join(' · ');
  const feed = {success:ui('已连接'),error:ui('源连接失败'),empty:ui('源本次无数据'),unknown:ui('连接状态未知')}[market.transport];
  $('hero-scope').textContent = [histories, feed, market.source?.startsWith('robinhood:') ? 'Robinhood' :
   data.synthetic ? ui('合成行情') : market.source].filter(Boolean).join(' · ') || ui('等待来源记录');
  $('notice').textContent = data.synthetic ? ui('此回放的行情、新闻与成交均为虚构。') :
   data.replay ? ui('按截点读取已闭合行情与可见的交易记录。') : ui('按已收到的闭合 K 线观察。');
  const basis = market.price_basis;
  $('meta').textContent = [
   market.source,
   ui('价格口径 ') + (basis?.version ? basis.adjustment + ' / ' + basis.version : basis?.adjustment || ui('待确认')),
   ui('收盘 ') + time(market.close_at),
   ui('可见 ') + time(market.known_at),
   (data.synthetic ? ui('实际导入 ') : ui('实际接收 ')) + time(market.received_at),
   ui('行情连接 ') + (feed || ui('回放')) + (market.transport_checked_at ? ' · ' + time(market.transport_checked_at) : ''),
   ui('新闻连接 ') + market.news_connection,
   'L2 ' + (market.level2.status === 'available' ? ui('有记录') : reason(market.level2.reason))
  ].filter(Boolean).join(' · ');
  const quality = market.chart_gap_reason || market.freshness_reason;
  const gapWarning = market.chart_gap_reason ? ui('图表存在缺口 · ') + reason(quality) : '';
  $('quality-warning').textContent = market.transport === 'error' ? ui('行情源连接失败，显示已记录数据。') :
   gapWarning || (quality && quality !== 'outside_regular_session' ? reason(quality) : '');
  $('quality-warning').hidden = !$('quality-warning').textContent;
  $('chart-period').textContent = data.symbol + '  ·  ' + chart.timeframe + '  ·  ET';
 }

 function renderPlans() {
  $('thread-count').textContent = data.threads.length + ui(' 条');
  const container = $('thread-rows');
  const focused = document.activeElement?.dataset.threadId;
  const controls = data.threads.map(row => {
   const button = node('button', undefined, 'thread-plan-row');
   button.type = 'button';
   button.dataset.threadId = row.thread_id;
   button.setAttribute('aria-pressed', String(row.thread_id === selected));
   button.setAttribute('aria-controls', 'copilot-body');
   const key = node('span', row.thread_id.slice(0, 2), 'thread-plan-key');
   key.setAttribute('aria-hidden', 'true');
   const label = node('div', undefined, 'thread-plan-label');
   label.append(node('strong', threadName(row)), node('span',
    (row.side === 'flat' ? ui('空仓') : row.allocated_shares + ui(' 股')) + ui('  ·  确认 ') + row.plan.decision_tf, 'numbers'));
   const state = node('span', actions[row.rule] || row.rule, 'thread-plan-state');
   state.dataset.tone = caution.has(row.rule) ? 'warning' : row.rule === 'continue_plan' ? 'ok' : 'quiet';
   const treatment = node('div', undefined, 'thread-plan-treatment');
   treatment.append(state);
   if (row.urgency && row.urgency !== 'none') treatment.append(node('span',
    ui('新闻 · ') + urgencyNames[row.urgency], row.urgency === 'now' ? 'warning' : 'small'));
   button.append(key, label, treatment, node('span', '›', 'thread-chevron'));
   button.lastChild.setAttribute('aria-hidden', 'true');
   button.addEventListener('click', () => {
    if (selected === row.thread_id) return;
    evidenceFocus = null;
    pinnedBar = null;
    evidenceDirection = null;
    if (!sharesChartMarket(row, data.chart) || selection()?.opened.mode !== row.opened.mode) {
     load({symbol:data.symbol, cutoff:data.as_of,
      timeframe:data.chart.timeframe, threadId:row.thread_id});
     return;
    }
    selected = row.thread_id;
    selectedBySymbol.set(data.symbol, selected);
    renderPlans();
    renderBrief();
    renderMarketChart();
   });
   return button;
  });
  container.replaceChildren(...controls);
  controls.find(control => control.dataset.threadId === focused)?.focus({preventScroll:true});
 }

 function conditionText(name, condition) {
  if (!condition || ['unset','inactive'].includes(condition.status)) return '';
  const c = condition.clock;
  const comp = {lt:'<',lte:'≤',gt:'>',gte:'≥'}[condition.comparator] || condition.comparator;
  const field = c.kind === 'quote' ? ({bid:ui('买一'),ask:ui('卖一')}[c.side] || c.side) : c.timeframe + ui(' 收盘');
  return ({entry_confirmation:ui('确认'), structural_invalidation:ui('失效'),hard_stop:ui('保护复核')}[name]) +
   ' · ' + field + ' ' + comp + ' ' + price(condition.level_usd);
 }

 function briefBlock(title, content, extra = '') {
  const section = node('section', undefined, 'thread-brief-block ' + extra);
  section.append(node('h3', title), node('p', content));
  return section;
 }

 function latestChange(row) {
  const hit = row.hard_boundary;
  const condition = row.conditions.structural_invalidation;
  const failed = row.evidence.find(ref => ref.groups.includes('risk') &&
   ref.roles.includes('structural_invalidation') && ref.kind === 'bar_close');
  let marketChange = '';
  if (hit) marketChange = time(hit.evidence.event_at) + ui(' 收盘 ') + price(hit.evidence.value_usd) +
   (hit.gap_across_level ? ui('，跳空越过 ') : ui('，达到 ')) + price(hit.level_usd) + ui(' 保护位。');
  else if (row.rule === 'setup_invalidated' && failed) {
   marketChange = time(failed.event_at) + ui(' 收盘 ') + price(failed.value_usd) + ui('，跌破 ') + price(condition.level_usd) + ui('。');
  } else if (condition?.observed && condition.status === 'clear') {
   marketChange = condition.clock.timeframe + ui(' 收盘 ') + price(condition.observed.value_usd) + ui('，结构条件保持有效。');
  }
  const actionableNews = row.evidence.find(ref => ref.kind === 'news' &&
   (ref.urgency === 'now' || ref.family_effect === 'challenges' || ref.correction));
  if (actionableNews) {
   marketChange += (actionableNews.correction ? ui('公告已更正。') :
    actionableNews.governance ? ui('公司领导层事件触发计划复核。') :
    actionableNews.urgency === 'now' ? ui('宏观事件触发计划提醒。') : ui('新闻挑战原计划。'));
  }
  const recorded = row.latest_ledger_change;
  return [marketChange, recorded?.kind === 'fill' ?
   time(recorded.as_of) + ui(' 人工记账') + (recorded.side === 'buy' ? ui('买入 ') : ui('卖出 ')) + recorded.shares + ui(' 股。') :
   recorded?.kind === 'plan_confirmed' ? ui('已人工确认计划修订 ') + recorded.revision + ui('。') : ''].filter(Boolean).join(' ')
   || ui('等待下一次计划相关的已闭合证据。');
 }

 function actionText(row) {
  if (row.rule === 'needs_reconciliation') return ui('核对行情与账本的价格口径 · ') + reason(row.price_basis.reason);
  if (row.hard_boundary) return ui('持仓仍为 ') + row.allocated_shares + ui(' 股，按原保护计划人工复核。');
  if (row.rule === 'intraday_position_at_close')
   return ui('收盘仍持有 ') + row.allocated_shares + ui(' 股日内仓位，需要人工复核。');
  if (row.rule === 'setup_invalidated' && row.side === 'long') return ui('复核现有 ') + row.allocated_shares + ui(' 股日内仓位。');
  if (row.rule === 'setup_invalidated') return ui('日内剧本结束，当前空仓。');
  if (row.rule === 'continue_plan') return row.side === 'long' ?
   ui('按原计划继续持有 ') + row.allocated_shares + ui(' 股。') : ui('继续跟踪这个计划，当前空仓。');
  return (actions[row.rule] || row.rule) + ui('，') + (row.side === 'long' ? ui('当前持有 ') + row.allocated_shares + ui(' 股。') : ui('当前空仓。'));
 }

 function evidenceLabel(ref) {
  if (ref.kind === 'news') return ui(ref.headline) || ui('新闻版本 ') + ref.version_rank;
  return [ref.timeframe, ref.field === 'low' ? ui('摆点低价') : ref.kind === 'quote' ? ui('报价') : ui('收盘'),
   price(ref.value_usd)].filter(Boolean).join(' · ');
 }

 function evidenceMeta(ref) {
  if (ref.kind === 'news') {
   return [urgencyNames[ref.urgency], newsEffects[ref.thesis_effect], 'v' + ref.version_rank].filter(Boolean).join(' · ');
  }
  return [time(ref.event_at), ...(ref.roles || []).map(role => roleNames[role]).filter(Boolean)].join(' · ');
 }

 function revealEvidence(ref, navigate = true) {
  const target = ref.kind === 'bar_close' ? data.chart.bars.find(bar => bar.id === ref.id) : null;
  evidenceFocus = ref;
  pinnedBar = target || null;
  renderBrief();
  renderMarketChart();
  if (ref.kind === 'bar_close' && !target && ref.timeframe && ref.timeframe !== data.chart.timeframe) {
   return load({symbol:data.symbol, cutoff:data.as_of, timeframe:ref.timeframe, reveal:navigate});
  }
  if (navigate) focusEvidenceTarget();
 }

 function focusEvidenceTarget() {
  if (pinnedBar && evidenceFocus?.kind === 'bar_close') {
   const target = [...$('chart').querySelectorAll('.bar-hit-target')].find(bar => bar.dataset.barId === pinnedBar.id);
   target?.focus({preventScroll:true});
   $('market-chart').scrollIntoView({block:'nearest'});
  } else if (evidenceFocus?.kind === 'news') {
   $('thread-evidence-inspector')?.focus({preventScroll:true});
   $('thread-evidence-inspector')?.scrollIntoView({block:'nearest'});
  }
 }

 function evidenceItem(ref) {
  const button = node('button', undefined, 'thread-evidence-row');
  button.type = 'button';
  button.dataset.evidence = ref.id;
  button.setAttribute('aria-pressed', String(evidenceFocus?.id === ref.id));
  const group = ref.groups.includes('risk') ? 'risk' : ref.kind === 'news' ? 'news' : 'bar';
  const icon = node('span', group === 'risk' ? '!' : group === 'news' ? '▤' : '⌁', 'thread-evidence-icon');
  icon.dataset.tone = group;
  icon.setAttribute('aria-hidden', 'true');
  const text = node('span', undefined, 'thread-evidence-caption');
  text.append(node('strong', evidenceLabel(ref)), node('span', evidenceMeta(ref), 'numbers'));
  button.append(icon, text, node('span', '›', 'thread-chevron'));
  button.lastChild.setAttribute('aria-hidden', 'true');
  button.addEventListener('click', () => revealEvidence(ref));
  return button;
 }

 function addDataRow(parent, title, value) {
  if (value == null || value === '') return;
  parent.append(node('dt', title), node('dd', value));
 }

 function providerTime(stamp) {
  const fraction = /\.\d{7,9}(?=Z$)/.exec(stamp || '');
  return fraction ? time(stamp.replace(fraction[0], '')).replace(' ET', fraction[0] + ' ET') : time(stamp);
 }

 function newsDetails(ref) {
  const values = node('dl', undefined, 'thread-facts numbers');
  addDataRow(values, ui('来源 / 版本'), [ref.publisher || ref.source, 'v' + ref.version_rank].join(' · '));
  addDataRow(values, ui('原始发布时间'), providerTime(ref.created_at));
  addDataRow(values, ui('来源更新时间'), providerTime(ref.updated_at || ref.event_at));
  const simulated = ['synthetic','public_time_simulated'].includes(ref.mode);
  addDataRow(values, simulated ? ui('模拟可见时间') : ui('可见时间'), time(ref.known_at));
  addDataRow(values, simulated ? ui('本地导入时间') : ui('本地接收时间'), time(ref.received_at));
  if (ref.governance) {
   const states = {active:ui('限制新增敞口'), watch:ui('传闻待核实'), resolved:ui('已复职'), expired:ui('已到期')};
   addDataRow(values, ui('公司领导层事件'), ref.governance.issuer + ' · ' + (states[ref.governance.status] || ref.governance.status));
   addDataRow(values, ui('确认依据'), ref.governance.attribution);
  }
  addDataRow(values, ui('路由'), [urgencyNames[ref.urgency], newsEffects[ref.thesis_effect]].filter(Boolean).join(' · '));
  addDataRow(values, ui('原因'), ref.reason && reason(ref.reason));
  if (ref.expectation) addDataRow(values, ui('预期'), [ref.expectation, ref.expectation_source].filter(Boolean).join(' · '));
  if (ref.surprise) addDataRow(values, ui('意外程度'), ref.surprise);
  if (ref.price_reaction?.spread_bps) addDataRow(values, ui('截点点差'), displayNumber(ref.price_reaction.spread_bps, 2) + ' bp');
  return values;
 }

 function evidenceInspector(ref) {
  const card = node('section', undefined, 'thread-evidence-inspector');
  card.id = 'thread-evidence-inspector';
  card.tabIndex = -1;
  const heading = node('div', undefined, 'workbench-heading');
  const dismiss = node('button', ui('关闭'), 'thread-minor');
  dismiss.type = 'button';
  dismiss.addEventListener('click', () => {
   const id = evidenceFocus?.id;
   clearFocus();
   [...$('copilot-body').querySelectorAll('[data-evidence]')].find(button => button.dataset.evidence === id)?.focus();
  });
  heading.append(node('h3', ref.kind === 'news' ? ui('新闻版本') : ui('行情证据')), dismiss);
  card.append(heading, node('p', evidenceLabel(ref), 'thread-inspector-title'));
  if (ref.kind === 'news') {
   card.append(newsDetails(ref));
   if (ref.summary) showDetails(card, ui('新闻摘要'), ref.summary);
   for (const previous of ref.supersedes || []) {
    const earlier = node('details');
    earlier.append(node('summary', ui('查看旧版 v') + previous.version_rank), node('p', ui(previous.headline)),
     newsDetails(previous));
    card.append(earlier);
   }
  } else {
   const values = node('dl', undefined, 'thread-facts numbers');
   addDataRow(values, ui('来源'), ref.source);
   addDataRow(values, ui('闭合时间'), time(ref.event_at));
   addDataRow(values, ui('可见时间'), time(ref.known_at));
   if (ref.confirmed_at) addDataRow(values, ui('摆点确认'), time(ref.confirmed_at));
   if (ref.received_at) addDataRow(values, ref.visibility?.includes('synthetic') ? ui('实际导入') : ui('实际接收'), time(ref.received_at));
   if (ref.visibility?.length) addDataRow(values, ui('口径'),
    ref.visibility.includes('synthetic') ? ui('模拟时钟') :
     ref.visibility.includes('historical_reconstruction') ? ui('历史重建') : ui('已记录接收'));
   card.append(values);
   if (!pinnedBar && ref.kind === 'bar_close') card.append(node('p', ui('当前图表窗口没有该根 K 线。'), 'warning'));
  }
  return card;
 }

 function modelEvidence(ref) {
  const item = node('details', undefined, 'thread-model-evidence');
  item.dataset.citedId = ref.id;
  item.dataset.citationSide = ref.side;
  const label = {quote:ui('买卖报价 (BBO)'),level2:ui('盘口深度 (L2)'),bar_close:evidenceLabel(ref),
   news:ui(ref.headline) || ui('新闻版本')}[ref.kind];
  item.append(node('summary', (ref.side === 'opposing' ? ui('反对') : ui('支持')) + ' · ' + label));
  const facts = node('dl', undefined, 'thread-facts numbers');
  addDataRow(facts, ui('证据 ID'), ref.id);
  addDataRow(facts, ui('来源'), [ref.source, ref.routing].filter(Boolean).join(' · '));
  if (ref.stream_source) addDataRow(facts, ui('归档行情流'), [ref.stream_source, ref.stream_timeframe].join(' · '));
  if (ref.original_id) addDataRow(facts, ui('来源 ID / 版本'), [ref.original_id, ref.version].filter(Boolean).join(' · '));
  addDataRow(facts, ui('事件时间'), time(ref.event_at));
  addDataRow(facts, ui('可见时间'), time(ref.known_at));
  const simulated = ['synthetic','public_time_simulated'].includes(ref.mode);
  addDataRow(facts, simulated ? ui('模拟接收') : ui('归档接收'), time(ref.received_at));
  if (ref.expires_at) addDataRow(facts, ui('有效至'), time(ref.expires_at));
  if (ref.timestamp_basis) addDataRow(facts, ui('时间戳口径'), ref.timestamp_basis);
  const shares = value => value == null ? '' : ' × ' + value + ui(' 股');
  if (ref.kind === 'quote') {
   if (ref.bid != null) addDataRow(facts, ui('买一'), price(ref.bid) + shares(ref.bid_size));
   if (ref.ask != null) addDataRow(facts, ui('卖一'), price(ref.ask) + shares(ref.ask_size));
   if (ref.value_usd != null && ref.bid == null && ref.ask == null)
    addDataRow(facts, ref.field === 'bid' ? ui('买一') : ui('卖一'), price(ref.value_usd));
   if (ref.spread_bps != null) addDataRow(facts, ui('点差'), displayNumber(ref.spread_bps) + ' bp');
   if (ref.venue_bid_time) addDataRow(facts, ui('买一时间'), time(ref.venue_bid_time));
   if (ref.venue_ask_time) addDataRow(facts, ui('卖一时间'), time(ref.venue_ask_time));
  }
  if (ref.kind === 'level2') {
   addDataRow(facts, ui('覆盖范围'), price(ref.coverage.lowest_bid) + ' – ' + price(ref.coverage.highest_ask));
   addDataRow(facts, ui('归档档数（买 / 卖）'), ref.sent_levels.join(' / '));
   addDataRow(facts, ui('已接收档数（买 / 卖）'), ref.received_levels.join(' / '));
   const ladder = levels => levels.map(([value, size]) => price(value) + shares(size)).join(' · ');
   addDataRow(facts, ui('买盘档位'), ladder(ref.bids));
   addDataRow(facts, ui('卖盘档位'), ladder(ref.asks));
  }
  if (ref.kind === 'bar_close' && ref.value_usd != null) addDataRow(facts, ui('收盘价'), price(ref.value_usd));
  item.append(facts);
  return item;
 }

 function modelDetails(row, model, recomputed = false) {
  const area = node('details', undefined, 'thread-model');
  const mode = {recorded:ui('实时归档'), offline_recomputed:ui('事后重算'), synthetic:ui('模拟模型')}[model.source];
  const state = {pending:ui('等待响应'),selected:mode || ui('已选择'),abstained:ui('弃权'),shadow:ui('影子运行'),
   unavailable:ui('规则判断')}[model.status] || model.status;
  area.append(node('summary', recomputed ? ui('Jev · 事后模拟复算') : 'Jev · ' + state));
  const fields = node('dl', undefined, 'thread-facts numbers');
  if (recomputed) {
   addDataRow(fields, ui('回放截点'), time(model.decision_as_of));
   addDataRow(fields, ui('复算结果'), {selected:ui('已选择'),abstained:ui('弃权'),unavailable:ui('不可用')}[model.status] || model.status);
  }
  addDataRow(fields, ui('模型状态'), model.reason && reason(model.reason));
  addDataRow(fields, ui('模型'), model.model || model.requested_model);
  if (model.responded_at) addDataRow(fields, ui('模型响应'), time(model.responded_at));
  if (Number.isFinite(model.elapsed_ms)) addDataRow(fields, ui('生成耗时'), model.elapsed_ms + ' ms');
  if (model.selection?.action) addDataRow(fields, ui('模型选择'), actions[model.selection.action] || model.selection.action);
  if (model.selection?.confidence != null) addDataRow(fields, ui('模型置信度'), model.selection.confidence);
  if (!recomputed) addDataRow(fields, ui('价格口径'),
   row.price_basis.status === 'matched' ? ui('已对齐') : reason(row.price_basis.reason));
  area.append(fields, ...(model.cited_evidence || []).map(modelEvidence));
  return area;
 }

 function renderBrief() {
  const row = selection();
  if (!row) return;
  const body = $('copilot-body');
  const modelOpen = body.querySelector('.thread-model')?.open;
  const opener = document.activeElement?.dataset.evidence;
  $('copilot-stance').textContent = row.thread_id;
  $('copilot-stance').setAttribute('data-tone', 'ok');
  $('copilot-env').textContent = '';
  const plan = briefBlock(ui('原计划'), ui(row.plan.thesis));
  const planMeta = [row.plan.decision_tf + ui(' 确认'), row.plan.observe_tf + ui(' 观察'),
   row.average_cost_usd != null && ui('成本 ') + price(row.average_cost_usd)].filter(Boolean);
  plan.append(node('div', planMeta.join(' · '), 'thread-block-meta numbers'));
  const change = briefBlock(ui('自上次以来'), latestChange(row));
  const action = briefBlock(ui('当前动作'), actionText(row), caution.has(row.rule) ? 'thread-action caution' : 'thread-action');
  const changes = Object.entries(row.conditions).map(([name, condition]) => conditionText(name, condition)).filter(Boolean);
  const condition = node('div', undefined, 'thread-change-conditions');
  condition.append(node('span', ui('改变条件')), node('span', changes.join(' / ') || ui('查看原计划'), 'numbers'));
  action.append(condition);
  const evidence = node('section', undefined, 'thread-evidence');
  const header = node('div', undefined, 'workbench-heading');
  header.append(node('h3', ui('证据')), node('span', row.evidence.length + ui(' 条')));
  evidence.append(header);
  const tabs = node('div', undefined, 'thread-evidence-tabs');
  for (const [key, caption] of [[null,ui('全部')], ['support',ui('支持')], ['risk',ui('风险')], ['context',ui('背景')]]) {
   const button = node('button', caption);
   button.type = 'button';
   button.setAttribute('aria-pressed', String(evidenceDirection === key));
   button.addEventListener('click', () => {
    evidenceDirection = key;
    renderBrief();
    [...body.querySelectorAll('.thread-evidence-tabs button')].find(tab => tab.textContent === caption)?.focus();
   });
   tabs.append(button);
  }
  const sorted = [...row.evidence].sort((a, b) => {
   const priority = ref => ref.groups.includes('risk') || ref.urgency === 'now' ? 0 : ref.kind === 'news' ? 1 :
    ref.roles.includes('structural_invalidation') ? 2 : 3;
   return priority(a) - priority(b) || (b.event_at || '').localeCompare(a.event_at || '');
  });
  const visible = evidenceDirection ? sorted.filter(ref => ref.groups.includes(evidenceDirection)) : sorted;
  evidence.append(tabs);
  if (evidenceFocus) evidence.append(evidenceInspector(evidenceFocus));
  evidence.append(...visible.slice(0,3).map(evidenceItem));
  if (visible.length > 3) {
   const extras = node('details', undefined, 'thread-more-evidence');
   extras.append(node('summary', ui('其余 ') + (visible.length - 3) + ui(' 条证据')), ...visible.slice(3).map(evidenceItem));
   evidence.append(extras);
  }
  if (!visible.length) evidence.append(node('p', ui('截点内没有该类证据。'), 'small'));
  const model = modelDetails(row, row.jev);
  model.open = !!modelOpen;
  body.replaceChildren(plan, change, action, evidence, model);
  if (row.recomputed_jev) body.append(modelDetails(row, row.recomputed_jev, true));
  if (opener && !evidenceFocus) [...body.querySelectorAll('[data-evidence]')]
   .find(button => button.dataset.evidence === opener)?.focus({preventScroll:true});
 }

 function barDescription(bar) {
  return data.symbol + ' ' + data.chart.timeframe + ' · ' + time(bar.time) +
   '\nO ' + displayNumber(bar.open) + '    H ' + displayNumber(bar.high) +
   '    L ' + displayNumber(bar.low) + '    C ' + displayNumber(bar.close) +
   '    V ' + Number(bar.volume || 0).toLocaleString('en-US');
 }

 function renderMarketChart() {
  const {chart} = data;
  const frame = engineFrames[chart.timeframe];
  const periods = $('thread-chart-periods');
  if (!periods.children.length) {
   for (const unit of chart.timeframes) {
    const button = node('button', unit);
    button.type = 'button';
    button.dataset.chartPeriod = unit;
    button.addEventListener('click', () => {
     if (data.chart.timeframe === unit) return;
     pinnedBar = null;
     evidenceFocus = null;
     load({symbol:data.symbol, cutoff:data.as_of, timeframe:unit});
    });
    periods.append(button);
   }
  }
  for (const button of periods.children) button.setAttribute('aria-pressed', String(button.dataset.chartPeriod === chart.timeframe));
  const levels = data.threads.filter(row => sharesChartMarket(row, chart)).flatMap(row => row.levels.map(level => ({
   ...level, label:row.thread_id + ' ' + levelNames[level.kind]
  })));
  $('thread-chart-levels').replaceChildren(...levels.map(level => {
   const item = node('span', undefined, 'thread-level');
   item.dataset.levelKind = level.kind;
   item.append(node('span', level.label), node('b', price(level.price), 'numbers'));
   return item;
  }));
  const row = selection();
  const markers = new Map(sharesChartMarket(row, chart) ?
   row.evidence.filter(ref => ref.kind === 'bar_close').map(ref => [ref.id,ref]) : []);
  renderChart(chart.bars, {timeframe:frame, symbol:data.symbol}, [], {
   levels, markers, focusedAt:pinnedBar?.time, barDescription, markerTitle:evidenceLabel,
   onEvidence:ref => revealEvidence(ref, false),
   onBar:bar => { pinnedBar = bar; renderMarketChart(); }
  });
  $('focus-info').toggleAttribute('data-focused', !!pinnedBar);
  $('focus-info').textContent = pinnedBar ? ui('已定位 ') + time(pinnedBar.time) + ' · ' + data.chart.timeframe :
   evidenceFocus?.kind === 'bar_close' ? ui('此周期或窗口缺少所选 K 线') : '';
  $('clear-focus').disabled = !pinnedBar && !evidenceFocus;
  $('chart-tooltip').textContent = chart.bars.length ? barDescription(pinnedBar || chart.bars.at(-1)) : '';
 }

 function clearFocus() {
  evidenceFocus = null;
  pinnedBar = null;
  if (!data) return;
  renderBrief();
  renderMarketChart();
 }

 function changeLabel(item) {
  const captions = {opened:ui('登记计划'),closed:ui('关闭计划'),plan_confirmed:ui('人工确认计划修订'),
   structural_invalidation:ui('结构失效'),hard_stop:ui('保护复核'),candidate_stop:ui('候选保护')};
  if (item.kind === 'fill') return ui('人工记账') + (item.side === 'buy' ? ui('买入 ') : ui('卖出 ')) + item.shares + ui(' 股 ') + price(item.price_usd);
  if (item.kind === 'news') return ui(item.headline) || ui('新闻版本');
  return [captions[item.kind] || item.kind, item.level_usd ? price(item.level_usd) : ''].filter(Boolean).join(' ');
 }

 function jumpTo(stamp) {
  evidenceFocus = null;
  pinnedBar = null;
  return load({symbol:data.symbol, cutoff:stamp, timeframe:data.chart.timeframe});
 }

 function renderTimeline() {
  $('thread-timeline-clock').textContent = ui('截至 ') + time(data.as_of);
  const nav = $('thread-navigation');
  nav.hidden = !data.replay;
  if (data.replay) {
   const key = JSON.stringify(data.replay);
   if (nav.dataset.navigation !== key) {
    nav.dataset.navigation = key;
    const points = [...data.replay.anchors, {id:'session-close',label:ui('收盘'),as_of:data.replay.close}];
    nav.replaceChildren(...points.map(point => {
     const button = node('button', undefined, 'thread-anchor');
     button.type = 'button';
     button.dataset.replayAnchor = point.id;
     button.dataset.asOf = point.as_of;
     const stamp = nyTime(point.as_of);
     const shortTime = stamp.clock + (stamp.second === '00' ? '' : ':' + stamp.second);
     button.append(node('time', shortTime), node('span', ui(point.label)));
     button.addEventListener('click', () => jumpTo(point.as_of));
     return button;
    }));
   }
   for (const button of nav.children) button.setAttribute('aria-pressed',
    String(instant(button.dataset.asOf) === instant(data.as_of)));
  }
  const timeline = $('thread-changes');
  const summary = data.timeline.slice(0, 4);
  const make = item => {
   const line = node(data.replay && through(data.replay.start, instant(item.as_of)) ? 'button' : 'div',
    undefined, 'thread-change-row');
   const stamp = node('time', undefined, 'numbers');
   basicClock(stamp, item.as_of);
   const tag = node('span', item.thread_id || ui('共用'), 'thread-timeline-tag');
   if (item.thread_id) tag.title = item.thread_id;
   line.append(stamp, tag, node('span', changeLabel(item), 'thread-timeline-caption'));
   if (line.tagName === 'BUTTON') {
    line.type = 'button';
    line.addEventListener('click', () => jumpTo(item.as_of));
   }
   return line;
  };
  const rows = summary.map(make);
  if (data.timeline.length > summary.length) {
   const extras = node('details', undefined, 'thread-timeline-more');
   extras.append(node('summary', ui('查看更早变化')), ...data.timeline.slice(summary.length).map(make));
   rows.push(extras);
  }
  timeline.replaceChildren(...rows);
 }

 async function load({symbol, cutoff, timeframe, threadId, initial = false, reveal = false} = {}) {
  if (!$('token').value) return false;
  const sequence = ++request;
  const query = new URLSearchParams();
  if (initial && !data) {
   symbol ||= params.get('symbol');
   cutoff ||= params.get('as_of');
   timeframe ||= params.get('timeframe');
   threadId ||= params.get('thread_id');
  }
  threadId ||= selectedBySymbol.get(symbol || data?.symbol);
  if (threadId) query.set('selected_thread', threadId);
  if (symbol) query.set('symbol', symbol);
  if (cutoff) query.set('as_of', cutoff);
  if (timeframe) query.set('timeframe', timeframe);
  loading = true;
  $('thread-workbench').setAttribute('aria-busy', 'true');
  $('error').textContent = '';
  try {
   const response = await fetch('/threads?' + query, requestOptions());
   if (sequence !== request) return true;
   if (!response.ok) throw new Error(response.status === 401 ? ui('访问令牌无效。') : ui('计划读取失败 · HTTP ') + response.status);
   const next = await response.json();
   if (sequence !== request) return true;
   threadsAvailable = true;
   if (!next.threads?.length) return false;
   const picked = next.threads.find(row => row.thread_id === (next.selected_thread || threadId)) || next.threads[0];
   if (next.threads.some(row => row.as_of !== next.as_of) ||
       !sharesChartMarket(picked, next.chart) || next.market_snapshot_id !== next.chart.market_snapshot_id) throw new Error(ui('市场截点与计划不一致。'));
   selected = picked.thread_id;
   selectedBySymbol.set(next.symbol, selected);
   data = next;
   if (evidenceFocus?.kind === 'bar_close') pinnedBar = next.chart.bars.find(bar => bar.id === evidenceFocus.id) || null;
   else if (pinnedBar) pinnedBar = next.chart.bars.find(bar => bar.id === pinnedBar.id) || null;
   toggleWorkspace(true);
   renderSummary();
   renderPlans();
   renderBrief();
   renderMarketChart();
   renderTimeline();
   if (reveal) focusEvidenceTarget();
   return true;
  } catch (error) {
   if (sequence !== request) return true;
   if (!data) return false;
   $('error').textContent = error.message;
   $('status').textContent = ui('读取失败 · 上次截点');
   $('status').setAttribute('data-tone', 'warning');
   return true;
  } finally {
   if (sequence === request) {
    loading = false;
    $('thread-workbench').removeAttribute('aria-busy');
   }
  }
 }

 async function connect() {
  if (!legacy && (data || !checkedThreads)) {
   const loaded = await load({initial:true, cutoff:data?.replay ? data.as_of : null,
    symbol:data?.symbol, timeframe:data?.chart.timeframe});
   if (loaded) return;
   checkedThreads = true;
  }
  toggleWorkspace(false);
  if (data?.replay) replayCutoff = data.as_of;
  return refresh();
 }

 function reset() {
  if (!$('thread-workbench').hidden) {
   $('hero-symbol').textContent = ui('价格行为观察台');
   $('hero-context').textContent = '';
   $('hero-quote').hidden = true;
   $('status').textContent = ui('尚未读取数据');
   $('hero-scope').textContent = '';
   $('meta').textContent = '';
   $('quality-warning').hidden = true;
   $('thread-rows').replaceChildren();
   $('thread-changes').replaceChildren();
   $('thread-navigation').replaceChildren();
   delete $('thread-navigation').dataset.navigation;
  }
  request++;
  data = null;
  selected = null;
  evidenceFocus = null;
  pinnedBar = null;
  checkedThreads = false;
  threadsAvailable = false;
  loading = false;
  legacy = false;
  selectedBySymbol.clear();
  toggleWorkspace(false);
 }

 $('workbench-toggle').addEventListener('click', () => {
  legacy = !$('thread-workbench').hidden;
  if (legacy) request++;
  else checkedThreads = false;
  connect();
 });
 return {
  active:() => !legacy && !!data,
  connect, reset, clearFocus,
  selectSymbol:symbol => {
   evidenceFocus = null;
   pinnedBar = null;
   load({symbol, cutoff:data.replay ? data.as_of : null, timeframe:data.chart.timeframe});
  },
  poll:() => {
   if (loading || data.replay || document.hidden) return;
   load({symbol:data.symbol, timeframe:data.chart.timeframe});
  }
 };
})();
