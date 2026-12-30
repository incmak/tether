"""Every tmux keyboard producer has a documented boundary."""
import unittest_isolated  # noqa: F401
import ast
from pathlib import Path
import unittest


WRITES = {
    'codex_queue:_logical_line_starts.move': ('A', '/unqueue on a Codex pane, inside pull_back.'),
    'codex_queue:pull_back': ('A', '/unqueue on a Codex pane. Runs under SEND_LOCK and screen_write.'),
    'claude_dialog:act.press': ('A', '/dialog'),
    'claude_screen_canary:_card': ('C', 'The screen canary types its prompt into its own Claude on its own tmux socket, '
                                   'with a throwaway HOME and a local fake API. It never answers a card (B1482).'),
    'claude_dialog:act.type_text': ('A', '/dialog'),
    'captain_tab:_open_tab': ('C', 'Launches an agent in a new shell pane.'),
    'continuations:start': ('C', 'Starts a continuation in a new shell pane.'),
    'delegate:launch_in': ('C', 'Launches an agent in a verified shell pane.'),
    'delegate:start': ('C', 'Launches an agent in a new shell pane.'),
    'login_flow:LoginRunner.code': ('C', 'The dedicated sign-in process on its own tmux socket. It runs no conversation and no hook can hold it.'),
    'model_picker:press': ('A', '/model, /model-options, /subagent-stop'),
    'pane_view:key_commands': ('C', 'The live terminal passes through the user’s own typed bytes.'),
    'prompt_actions:Ledger.perform': ('A', '/prompt-action through PANEL_WRITE'),
    'server:Handler.do_POST': ('A', '/key and /mode'),
    'server:review_send': ('B', 'review_send reserves through stash, delivery and restore.'),
    'sleep_state:send_resume': ('C', 'Types a literal resume command into a shell under the chat\'s resume reservation. '
                                  'Callers: auto_resume.launch (the new shell of a bound tmux server, in a new session '
                                  'or owned window), restart_tab.restart (after it respawns the pane as a shell), '
                                  'server.resume_in_new_window and terminal_input.resume_session (a saved conversation '
                                  'from a shell), undo._reopen (the recorded agent in a new shell).'),
    'side_question:copy_answer': ('B', 'Automatic copy, bound to the observed overlay under the reservation.'),
    'tab_tidy:dismiss.menu_run': ('A', 'dismiss through agent-tab and coordinator, under screen_write; keys bound to the tmux server.'),
    'terminal_input:antigravity_command_submit': ('C', 'Antigravity slash commands only, after the idle composer check.'),
    'terminal_input:antigravity_submit': ('C', 'Antigravity only.'),
    'terminal_input:answer_program': ('B', 'The shell message route reserves before refreshing shell identity.'),
    'terminal_input:clear_draft': ('A', '/clear-draft, /input-draft, /unqueue and Stop. Review cleanup inherits its B reservation.'),
    'terminal_input:clear_own_claude_draft.press': ('B', 'review_send before delivery, Claude only.'),
    'terminal_input:clear_own_agy_draft': ('B', 'review_send before delivery, Antigravity only.'),
    'terminal_input:choose_permissions_tab': ('A', '/key with permissionsTab, checks the dialog before each arrow.'),
    'terminal_input:close_agy_panel': ('C', 'Antigravity only.'),
    'terminal_input:close_info_panel': ('B', 'Inherits the submit reservation.'),
    'terminal_input:clear_usage_limit_menu': ('A', 'agent_tab_cli send, under SEND_LOCK and ask_bridge.screen_reply.'),
    'terminal_input:fork_chat': ('C', 'Launches a fork in a new shell pane.'),
    'terminal_input:leave_scrollback': ('B', 'Inherits the submit reservation.'),
    'terminal_input:menu_choose': ('A', '/menu and task-tree/answer'),
    'terminal_input:menu_choose.press': ('A', '/menu and task-tree/answer'),
    'terminal_input:picker_choose.press': ('A', '/pick'),
    'terminal_input:card_key.press': ('A', '/key with card'),
    'terminal_input:respond_approval.press': ('A', '/approval'),
    'terminal_input:restore_check': ('B', 'review_send through restore'),
    'terminal_input:send_input_draft': ('A', '/input-draft, under SEND_LOCK and screen_write.'),
    'terminal_input:shell_submit': ('B', 'The shell message route reserves before refreshing shell identity.'),
    'terminal_input:stash_quiet_draft': ('B', 'review_send before delivery'),
    'terminal_input:start_agent': ('C', 'Requires a shell entry and checks it before launch.'),
    'terminal_input:stop_antigravity': ('A', '/key with stop on Antigravity, under SEND_LOCK and screen_write.'),
    'terminal_input:_codex_to_latest': ('B', 'A click on Codex\'s "Back to bottom" row, only for a submit read; inherits '
                                         'the submit reservation.'),
    'terminal_input:_leave_agent_view': ('A', 'stop_turn, /key with stop'),
    'terminal_input:_leave_claude_footer': ('A', 'stop_turn, /key with stop'),
    'terminal_input:stop_turn': ('A', '/key with stop'),
    'terminal_input:stop_codex': ('A', '/key with stop on Codex'),
    'terminal_input:submit': ('B', 'submit_locked. The rename routes use an A reservation around the same primitive.'),
    'terminal_input:type_text': ('A', '/type'),
    'terminal_input:unqueue': ('A', '/unqueue'),
}

# Routes that select a pane but do not use the Claude conversation screen.
EXEMPT_ROUTES = {
    'start': 'Verified shell entry.',
    'resume': 'Points to an existing agent or launches in a shell.',
    'fork': 'Launches a new shell pane.',
    'delegate': 'Launches from a shell. Later text delivery uses class B.',
    'restart-tab': 'Launches after shell respawn.',
    'tab-channel': 'Launches after shell respawn.',
    'continue': 'Launches in a new shell. Follow-up delivery uses class B.',
    'login/start': 'Creates a dedicated auth process on its own socket.',
    'pane_view': 'The interactive terminal fallback.',
}


class KeyboardSites(ast.NodeVisitor):
    def __init__(self):
        self.path = []
        self.sites = set()

    def visit_FunctionDef(self, node):
        self.visit_scope(node)

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def visit_scope(self, node):
        self.path.append(node.name)
        self.generic_visit(node)
        self.path.pop()

    def visit_Expr(self, node):
        if not isinstance(node.value, ast.Constant):  # ignore docstrings
            self.generic_visit(node)

    def visit_Constant(self, node):
        command = node.value.decode(errors='replace') if isinstance(node.value, bytes) else node.value
        if self.path and isinstance(command, str) and command.split(' ', 1)[0] in ('send-keys', 'paste-buffer'):
            self.sites.add('.'.join(self.path))


class InventoryTests(unittest.TestCase):
    def test_all_tmux_keyboard_sites_are_classified(self):
        actual = set()
        for path in Path(__file__).parent.glob('*.py'):
            if path.stem.startswith('test'):
                continue
            visit = KeyboardSites()
            visit.visit(ast.parse(path.read_text()))
            actual.update(f'{path.stem}:{site}' for site in visit.sites)
        self.assertEqual(actual, set(WRITES))
        for kind, boundary in WRITES.values():
            self.assertIn(kind, ('A', 'B', 'C'))
            self.assertTrue(boundary)
