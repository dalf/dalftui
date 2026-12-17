"""Open a web URL or a server folder on the dalftui desktop: the xdg-open stand-in's helper.

``open_url.py TARGET`` sends an http or https URL to the desktop's default
browser, or an existing directory to a VS Code Remote-SSH window (the folder
request Ctrl+B F3 uses), through the editor bridge of this SSH connection.

It exits 0 when the desktop handled the target, and NOT_HANDLED (3) otherwise,
with a short reason on stderr when there is one: the xdg-open stand-in then runs
the system xdg-open. This helper never runs xdg-open itself.

Inside tmux, bridge credentials come from the environment of the session's most
recent attached client, like F3: config/tmux.conf keeps them out of panes, and a
pane outlives the connection that created it. Outside tmux (a plain SSH login
shell) they come from this process's environment; a shell without them leaves
the target to the system xdg-open quietly.
Requires Linux /proc inside tmux; runs with the server's python3.
"""
import errno
import os
import sys
import time
from urllib.parse import urlsplit

from bridge_protocol import LEGACY_URL_ERROR, SOCKET_ENV, TOKEN_ENV

from .. import vscode
from . import session_owner, tmux_editor

NOT_HANDLED = 3
# A reconnecting launcher takes the session over: its new client appears shortly.
RETRY_DELAY = 0.7
RETRY_ERRORS = (errno.ENOENT, errno.ECONNREFUSED)
UPDATE_HINT = 'Update dalftui on your computer to open URLs from this server.'
NO_BRIDGE = ('No dalftui editor bridge in this shell. '
             'Connect with the dalftui SSH launcher to open it on your computer.')


class NotHandled(Exception):
    """The desktop cannot take this target; the message explains why, if not empty."""


def web_url(target):
    try:
        return urlsplit(target).scheme.lower() in ('http', 'https')
    except ValueError:
        return False


def client_session(client):
    """The client's session ID as pane_session gives it: tmux 3.4 escapes "$" in output."""
    match = session_owner.SESSION_ID.match(client.session)
    return match.group(1) if match else client.session


def client_credentials():
    """Credentials from the environment of the pane's session's most recent client."""
    try:
        session = session_owner.pane_session()
        clients = [client for client in session_owner.list_clients()
                   if client_session(client) == session]
    except session_owner.TmuxError as error:
        raise NotHandled(f'Cannot read the tmux session: {error}') from error
    if not clients:
        raise NotHandled('No terminal is attached to this tmux session.')
    client = max(clients, key=session_owner.Client.recency)
    started = session_owner.process_start(client.pid)
    try:
        env = tmux_editor.client_environment(client.pid)
    except OSError as error:
        raise NotHandled('The tmux client closed. Try again.') from error
    # A PID reused while reading would hand over another process's environment.
    if sys.platform.startswith('linux') and (
            started is None or session_owner.process_start(client.pid) != started):
        raise NotHandled('The tmux client closed. Try again.')
    return env.get(SOCKET_ENV), env.get(TOKEN_ENV)


def credentials(environ=None):
    environ = os.environ if environ is None else environ
    if environ.get('TMUX') and environ.get('TMUX_PANE'):
        endpoint, token = client_credentials()
        if not endpoint:
            raise NotHandled(NO_BRIDGE)
        return endpoint, token
    # A shell the launcher did not start (plain ssh, a VS Code Remote-SSH terminal):
    # the system xdg-open handles the target as before, without a dalftui message.
    endpoint, token = environ.get(SOCKET_ENV), environ.get(TOKEN_ENV)
    if not endpoint:
        raise NotHandled('')
    return endpoint, token


def unreachable(error):
    cause = error.__cause__
    return isinstance(cause, OSError) and cause.errno in RETRY_ERRORS


def send(operation):
    """Run operation(endpoint, token), once more if a reconnect replaced the bridge."""
    current = credentials()
    try:
        operation(*current)
    except RuntimeError as error:
        if not unreachable(error):
            raise
        time.sleep(RETRY_DELAY)
        try:
            renewed = credentials()
        except NotHandled:
            raise error from None
        if renewed == current:
            raise
        operation(*renewed)


def open_target(target):
    if web_url(target):
        problem = vscode.url_host_problem(target)  # ValueError for an unsupported URL.
        if problem:
            raise NotHandled(problem)
        try:
            send(lambda endpoint, token: vscode.open_url_request(endpoint, target, token))
        except RuntimeError as error:
            if str(error) == LEGACY_URL_ERROR:
                raise NotHandled(f'{UPDATE_HINT}\n{target}') from error
            raise
        return
    if os.path.isdir(target):
        folder = os.path.realpath(target)
        send(lambda endpoint, token: vscode.request(endpoint, folder, token))
        return
    raise NotHandled('')


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print('Usage: open_url.py URL-OR-DIRECTORY', file=sys.stderr)
        return NOT_HANDLED
    try:
        open_target(args[0])
    except NotHandled as error:
        if str(error):
            print(f'dalftui: {error}', file=sys.stderr)
        return NOT_HANDLED
    except (OSError, ValueError, RuntimeError) as error:
        print(f'dalftui: {error}', file=sys.stderr)
        return NOT_HANDLED
    return 0
