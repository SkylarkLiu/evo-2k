set -eu
cd "$(dirname "$0")"
export PYTHONPATH="$PWD/frozen"
tmp=$(mktemp -d)
python3 frozen/tools/nba_dataset_io.py import --db "$tmp/archive.db" frozen/datasets/nba_hist_202{6,7}.jsonl.gz
python3 prepare_10.py "$tmp/archive.db" .
python3 replay.py
python3 metrics.py
