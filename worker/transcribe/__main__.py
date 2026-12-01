import sys

from . import libs
from .cli import main

if __name__ == "__main__":
    libs.ensure(["-m", __package__, *sys.argv[1:]])
    sys.exit(main(sys.argv[1:]))
