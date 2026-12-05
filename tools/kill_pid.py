import os, signal, sys
for p in sys.argv[1:]:
    try:
        os.kill(int(p), signal.SIGKILL); print("killed", p)
    except Exception as e:
        print("fail", p, e)
