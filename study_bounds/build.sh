set -eu
export PYTHONPATH="$PWD/frozen"
python3 convert.py
python3 frozen/tools/nba_dataset_io.py import --db seven.db ../datasets/nba_hist_202{1,2,3,4,5,6,7}.jsonl.gz
python3 exclude.py
python3 prepare_10.py seven.db .
