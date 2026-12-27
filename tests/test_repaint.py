"""Keyboard handling in the main case list."""

from unittest.mock import Mock, call

from curitz import cli
from curitz.culistbox import BoxSize


def test_ctrl_l_forces_a_terminal_refresh_without_rebuilding_the_list(monkeypatch):
    screen = Mock()
    screen.getmaxyx.return_value = (24, 80)
    screen.getch.side_effect = [cli.curses.KEY_DOWN, ord("\f"), ord("q")]
    monkeypatch.setattr(cli, "screen_size", BoxSize(*screen.getmaxyx()))
    monkeypatch.setattr(cli, "session", Mock())
    cli.session.get_caseids.return_value = []
    monkeypatch.setattr(cli, "notifier", Mock())
    cli.notifier.poll.return_value = None
    monkeypatch.setattr(cli, "lb", Mock())
    monkeypatch.setattr(cli, "cases", {})
    monkeypatch.setattr(cli, "cases_selected", [])
    monkeypatch.setattr(cli.curses, "is_term_resized", lambda *args: False)
    monkeypatch.setattr(cli.curses, "doupdate", lambda: None)

    cli.runner(screen, cli.Config(Server="test"))

    screen.clearok.assert_called_once_with(True)
    screen.assert_has_calls([call.clearok(True), call.refresh()])
    cli.lb.set_elements.assert_called_once_with([])
