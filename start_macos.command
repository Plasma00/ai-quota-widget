#!/bin/bash
cd "$(dirname "$0")"
python3 -c "import PIL" 2>/dev/null || python3 -m pip install --user -q pillow 2>/dev/null
nohup python3 quota_widget.py >/dev/null 2>&1 &
