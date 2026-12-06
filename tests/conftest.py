"""pytest 公共夹具：把仓库根目录加入 sys.path，保证 `import app` / `import scripts` 可用。"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
