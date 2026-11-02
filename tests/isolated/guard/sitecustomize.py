# zlo batch-0 zero-cost guard: refuse to spawn the real Grok CLI from any test process.
# Loaded via PYTHONPATH only for OFF-9/G-0 runs; never installed into production.
import os, subprocess, time
_REAL = os.path.normcase(os.path.join(os.path.expanduser("~"), ".grok", "bin", "grok.exe"))
_LOG = os.environ.get("ZLO_GROK_GUARD_LOG", "")
_orig_init = subprocess.Popen.__init__

def _first(args):
    if isinstance(args, (list, tuple)) and args:
        return str(args[0])
    return str(args or "")

def _is_real_grok(a0):
    a = a0.strip().strip('"')
    n = os.path.normcase(a)
    base = os.path.basename(n)
    if n == _REAL:
        return True
    if base in ("grok", "grok.exe"):
        # bare name -> would resolve via PATH to the real CLI
        if not os.path.isabs(a) or n.startswith(os.path.normcase(os.path.dirname(_REAL))):
            return True
    return False

def _guarded(self, args, *a, **kw):
    a0 = _first(args)
    if _is_real_grok(a0) or (isinstance(args, str) and ".grok\\bin\\grok.exe" in args.lower()):
        if _LOG:
            try:
                with open(_LOG, "a", encoding="utf-8") as f:
                    import traceback
                    fr = [x for x in traceback.extract_stack()[:-1] if "site-packages" not in x.filename and "subprocess" not in x.filename]
                    where = ";".join("%s:%d:%s" % (os.path.basename(x.filename), x.lineno, x.name) for x in fr[-3:])
                    arg = list(args[1:3]) if isinstance(args, (list, tuple)) else []
                    arg = [x if str(x).startswith("-") or len(str(x)) < 24 else "<path>" for x in map(str, arg)]
                    f.write("%s pid=%d blocked=%s args=%s at=%s test=%s\n" % (time.strftime("%H:%M:%S"), os.getpid(), os.path.basename(a0), arg, where, os.environ.get("PYTEST_CURRENT_TEST", "").split(" ")[0]))
            except Exception:
                pass
        raise PermissionError("ZLO_GROK_GUARD: real grok.exe blocked in zero-cost test run")
    return _orig_init(self, args, *a, **kw)

subprocess.Popen.__init__ = _guarded
