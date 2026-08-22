# Auto-populate engram module when loaded as engram.tests
import sys
import importlib.util
from pathlib import Path

_src_dir = str(Path(__file__).resolve().parent.parent / 'src')
if _src_dir not in sys.path:
    sys.path.insert(0, _src_dir)

_engram_py = Path(_src_dir) / 'engram.py'
if _engram_py.exists():
    _spec = importlib.util.spec_from_file_location('_engram_real', str(_engram_py))
    if _spec is not None and _spec.loader is not None:
        _mod = importlib.util.module_from_spec(_spec)
        sys.modules['_engram_real'] = _mod
        _spec.loader.exec_module(_mod)

        _pkg = sys.modules.get('engram')
        if _pkg is not None:
            for _k, _v in _mod.__dict__.items():
                if not _k.startswith('__'):
                    setattr(_pkg, _k, _v)
            _pkg.__file__ = str(_engram_py)
        else:
            sys.modules['engram'] = _mod

