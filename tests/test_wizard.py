import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

class TTY(io.StringIO):
    def isatty(self):return True

class WizardTests(unittest.TestCase):
    def test_launcher_uses_checkout_environment_or_explicit_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp) / 'observer checkout'
            checkout.mkdir()
            launcher = checkout / 'Start-Monitor.command'
            shutil.copy(Path(__file__).resolve().parents[1] / launcher.name, launcher)
            sibling = Path(tmp) / 'robinhood-trading-infra/.venv/bin/python'
            sibling.parent.mkdir(parents=True)
            sibling.write_text('#!/bin/sh\necho sibling\n')
            sibling.chmod(0o755)
            env = os.environ.copy()
            env.pop('PA_OBSERVER_PYTHON', None)

            def launch():
                return subprocess.run([launcher], cwd=tmp, env=env, capture_output=True, text=True)

            missing = launch()
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn('setup-venv.sh', missing.stderr)
            local = checkout / '.venv/bin/python'
            local.parent.mkdir(parents=True)
            local.write_text('#!/bin/sh\necho "local $*"\n')
            local.chmod(0o755)
            self.assertEqual(launch().stdout.strip(), 'local -m pa_lens wizard')
            env['PA_OBSERVER_PYTHON'] = str(sibling)
            self.assertEqual(launch().stdout.strip(), 'sibling')

    def inputs(self,infra,db,*,confirm='yes'):
        return TTY('\n'.join(['','NVDA, SOXL','5m','regular','fixed','30','2','120',str(infra),str(db),confirm])+'\n')
    def infra(self,tmp):
        path=Path(tmp)/'infra';(path/'src/trading_execution').mkdir(parents=True)
        (path/'src/trading_execution/transport.py').touch();return path
    def test_confirmed_launch_uses_structured_arguments_only(self):
        from pa_lens.wizard import run_wizard
        with tempfile.TemporaryDirectory() as tmp:
            infra=self.infra(tmp);calls=[];out=TTY()
            self.assertTrue(run_wizard(calls.append,input_stream=self.inputs(infra,Path(tmp)/'new.db'),output_stream=out))
            argv=calls[0]
            self.assertEqual(argv[0],'poll-robinhood');self.assertIn('NVDA',argv);self.assertIn('SOXL',argv)
            self.assertEqual(argv[argv.index('--output')+1],'tui');self.assertNotIn('--accept-unknown',argv)
            self.assertEqual(argv[argv.index('--count')+1],'2')
            self.assertNotIn('允许探索UNKNOWN',out.getvalue())
    def test_cancel_and_eof_never_launch(self):
        from pa_lens.wizard import run_wizard
        with tempfile.TemporaryDirectory() as tmp:
            infra=self.infra(tmp)
            for stream in (self.inputs(infra,Path(tmp)/'new.db',confirm='no'),TTY('')):
                calls=[];self.assertFalse(run_wizard(calls.append,input_stream=stream,output_stream=TTY()));self.assertEqual(calls,[])
    def test_non_tty_fails_without_reading(self):
        from pa_lens.wizard import run_wizard
        class Pipe(io.StringIO):
            def readline(self,*args):raise AssertionError('must not prompt on pipe')
        with self.assertRaisesRegex(ValueError,'TTY'):run_wizard(lambda _:None,input_stream=Pipe(),output_stream=TTY())
    def test_swing_defaults_and_command_preview(self):
        from pa_lens.wizard import run_wizard
        with tempfile.TemporaryDirectory() as tmp:
            infra=self.infra(tmp);calls=[]
            out=TTY()
            run_wizard(calls.append,input_stream=TTY(f'2\n\n\n\n{infra}\nyes\n'),output_stream=out)
            self.assertEqual(calls, [['swing', '--symbols', 'SPY', 'QQQ', 'NVDA', '--warmup-days', '250',
                                     '--focus-bars', '25', '--infra-root', str(infra.resolve())]])
            self.assertIn('python -m pa_lens swing --symbols SPY QQQ NVDA', out.getvalue())
    def test_daily_and_derived15_force_regular_close_mode_infinite(self):
        from pa_lens.wizard import run_wizard
        with tempfile.TemporaryDirectory() as tmp:
            infra=self.infra(tmp)
            for period in ('15m','1d'):
                data=['1','NVDA',period,'close','10','infinite']+(['120'] if period=='15m' else [])+[str(infra),str(Path(tmp)/(period+'.db')),'yes']
                calls=[];run_wizard(calls.append,input_stream=TTY('\n'.join(data)+'\n'),output_stream=TTY())
                args=calls[0];self.assertEqual(args[args.index('--bounds')+1],'regular');self.assertIn('--align-close',args);self.assertNotIn('--count',args)
                self.assertNotIn('--accept-unknown',args)
    def test_invalid_inputs_reprompt_and_existing_db_not_overwritten(self):
        from pa_lens.wizard import run_wizard
        with tempfile.TemporaryDirectory() as tmp:
            infra=self.infra(tmp);old=Path(tmp)/'old.db';old.write_text('untouched')
            data=['monitor','NVDA;echo x','NVDA','2m','1m','bogus','extended','fixed','0','60','10001','1','0','120','/missing/path',str(infra),str(old),str(Path(tmp)/'new.db'),'yes']
            calls=[];out=TTY();run_wizard(calls.append,input_stream=TTY('\n'.join(data)+'\n'),output_stream=out)
            self.assertEqual(len(calls),1);self.assertEqual(old.read_text(),'untouched');self.assertIn('输入无效',out.getvalue())
    def test_ctrl_c_during_prompt_never_launches(self):
        from pa_lens.wizard import run_wizard
        class Interrupt(TTY):
            def readline(self,*args):raise KeyboardInterrupt()
        calls=[];self.assertFalse(run_wizard(calls.append,input_stream=Interrupt(),output_stream=TTY()));self.assertEqual(calls,[])
    def test_cli_pipe_rejected_promptly(self):
        import subprocess,sys
        result=subprocess.run([sys.executable,'-m','pa_lens','wizard'],input='NVDA\n',capture_output=True,text=True,timeout=5)
        self.assertNotEqual(result.returncode,0);self.assertIn('TTY',result.stderr)
