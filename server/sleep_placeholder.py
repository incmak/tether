"""The inert process that owns a sleeping tmux pane."""
import signal
import termios


def main():
    for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGTSTP):
        signal.signal(sig, signal.SIG_IGN)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.SIG_DFL)
    attrs = termios.tcgetattr(0)
    attrs[3] &= ~(termios.ECHO | termios.ECHONL)
    termios.tcsetattr(0, termios.TCSANOW, attrs)
    print('This tab is asleep. Tether ended the agent to free memory.\n'
          'Open the tab in Tether and send a message, or press Wake, to bring it back.', flush=True)
    while True:
        signal.pause()


if __name__ == '__main__':
    main()
