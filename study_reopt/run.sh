set -eu
export PYTHONPATH=.. OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
py=../study_bounds/.venv/bin/python
$py pre.py > pre.txt
$py solve.py > solve.txt
$py score.py --initial > score.txt
$py learn.py > learn.txt
$py control.py
$py score.py > score.txt
$py stats.py > stats.txt
$py audit.py > audit.txt
