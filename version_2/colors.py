# Terminal colours. Uses colorama when it is installed (needed on Windows); on Linux plain ANSI
# codes work, so vpcctl has no required third-party dependency.
try:
    from colorama import Fore, Style, init
    init(autoreset=True)
    GREEN, RED, YELLOW, CYAN = Fore.GREEN, Fore.RED, Fore.YELLOW, Fore.CYAN
    MAGENTA, BLUE, WHITE = Fore.MAGENTA, Fore.BLUE, Fore.WHITE
    RESET, BOLD = Style.RESET_ALL, Style.BRIGHT
except ImportError:
    GREEN, RED, YELLOW, CYAN = "\033[32m", "\033[31m", "\033[33m", "\033[36m"
    MAGENTA, BLUE, WHITE = "\033[35m", "\033[34m", "\033[37m"
    RESET, BOLD = "\033[0m", "\033[1m"
