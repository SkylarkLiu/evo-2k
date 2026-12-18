set -eu
for y in {2021..2027};do
 for table in schedule player_game_status game_rotations; do
 file=raw/${table}_$y.parquet
 curl -sfL --max-time 30 --retry 2 "https://basketball-data.billmill.org/nba/stats/$table/season=$y/data.parquet" -o "$file" || echo "missing $file"
 done
done
