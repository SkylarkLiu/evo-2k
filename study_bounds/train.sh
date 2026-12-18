set -eu
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
.venv/bin/python fit.py
.venv/bin/python hurdle.py
