import os
import sys

if __package__ in (None, ""):
    # Started as a script/directory (e.g. `python pio_sim`): make the package importable.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from pio_sim.main_window import main
else:
    from .main_window import main

main()
