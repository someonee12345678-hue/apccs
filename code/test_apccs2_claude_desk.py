"""Inputs: temporary fixtures. Outputs: apccs2_claude_desk test results. Errors: assertion failures."""
from datetime import datetime, UTC
import unittest
from unittest.mock import Mock
from apccs2_claude_desk import usage, work, update, TITLE

NOW = datetime(2026,1,7,tzinfo=UTC)


def comment(body: str='claude-run: demo', who: str='owner', time: str='2026-01-06T21:00:00Z') -> dict:
    """Inputs: body, author and time. Outputs: fake comment. Errors: none."""
    return dict(body=body,user=dict(login=who),created_at=time)


class Desk(unittest.TestCase):
    def test_usage(self) -> None:
        """Inputs: isolated fixtures. Outputs: verified usage behavior. Errors: assertion failure."""
        self.assertEqual('TIER: GREEN',usage([],'owner',NOW)[0])
        runs = [comment()]*31
        ignored = [comment('usage 95%','other'),comment(time='2026-01-06T20:59:59Z')]
        lines = usage(runs+ignored,'owner',NOW)
        self.assertEqual('TIER: AMBER',lines[0])
        self.assertIn('51%',lines[1])
        lines = usage([comment(),comment('usage 80%')],'owner',NOW)
        self.assertEqual('TIER: RED',lines[0])
        self.assertIn('calibration: 80% per run',lines)
        self.assertEqual('TIER: STOP',usage(runs,'owner',NOW,'  \n'.join(lines))[0])

    def test_protected(self) -> None:
        """Inputs: isolated fixtures. Outputs: verified protected behavior. Errors: assertion failure."""
        pr = dict(title='demo',url='link',createdAt='today',statusCheckRollup=[dict(conclusion='SUCCESS')])
        self.assertEqual(['- demo link'],work([], [dict(pr,files=[dict(path='.github/test')])],None))
        self.assertEqual(['Nothing for Claude.'],work([], [dict(pr,files=[dict(path='code/test')])],None))

    def test_main_run_state(self) -> None:
        """Inputs: isolated fixtures. Outputs: verified main-run behavior. Errors: assertion failure."""
        run = dict(createdAt='today',url='run-link')
        for unfinished in ({}, dict(conclusion=None), dict(conclusion='')):
            self.assertEqual(['Nothing for Claude.'],work([],[],dict(run,**unfinished)))
        for failed in ('failure','cancelled','timed_out'):
            self.assertEqual(['- Frozen files and all tests run-link'],
                             work([],[],dict(run,conclusion=failed)))
        self.assertEqual(['Nothing for Claude.'],work([],[],dict(run,conclusion='success')))

    def test_upsert(self) -> None:
        """Inputs: isolated fixtures. Outputs: verified upsert behavior. Errors: assertion failure."""
        github = Mock(side_effect=[[],[],{},[dict(title=TITLE,number=7,labels=[])],[],{}])
        for _ in range(2):
            update('owner',[],None,NOW,github)
        writes = [c.args for c in github.call_args_list if len(c.args)>1]
        self.assertEqual([None,7],[w[2] for w in writes])
        self.assertIn('Nothing for Claude.',writes[0][1]['body'])


if __name__ == "__main__":
    unittest.main()
