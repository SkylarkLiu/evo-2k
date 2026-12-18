import sqlite3
with sqlite3.connect('seven.db') as c:
 for day,k in [('2025-12-16','SAS@NYK'),('2026-12-11','SAS@BOS')]:
  c.execute('delete from nba_hist_player_stats where espn_event_id in (select espn_event_id from nba_hist_games where game_date_et=? and game_key=?)',(day,k))
  c.execute('delete from nba_hist_games where game_date_et=? and game_key=?',(day,k))
