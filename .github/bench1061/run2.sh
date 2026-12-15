set -e
export CI=true PYTHONPATH="$PWD/libs"
p=${PYTHON:-$HOME/pilot/.admin-venv/bin/python}
for m in repo old base;do for s in fresh repeat changed; do "$p" measure.py "$p" bench.py "$m" "$s"; "$p" check.py "$m" "$s"; done; done
