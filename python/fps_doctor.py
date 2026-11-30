"""fps_doctor - the old name of nomorelagspikes, kept so code written for fps-doctor keeps working.

    import fps_doctor            # is nomorelagspikes: the same module object, settings included
    python3 fps_doctor.py ...    # the same command line
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nomorelagspikes  # noqa: E402

if __name__ == "__main__":
    sys.exit(nomorelagspikes.main())
sys.modules[__name__] = nomorelagspikes
