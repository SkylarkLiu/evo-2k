set -eu
export PYTHONPATH="$PWD/frozen"
python3 frozen/tools/nba_dataset_io.py import --db archive.db frozen/datasets/nba_hist_202{6,7}.jsonl.gz
python3 prepare_10.py archive.db .
