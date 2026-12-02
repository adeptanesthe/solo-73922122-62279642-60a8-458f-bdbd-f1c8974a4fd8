"""Single worker: the SQLite book is the shared state and Flask sessions
live in memory.  Threads are enough for a drill desk."""

bind = "0.0.0.0:8000"
workers = 1
threads = 8
timeout = 120
accesslog = "-"
errorlog = "-"
