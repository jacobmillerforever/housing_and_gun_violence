"""Load only supported credentials from the ignored project .env file."""
import os


def load_local_env(root):
    path=root/'.env'
    if not path.is_file():return
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        name,sep,value=line.strip().partition('=')
        if not sep or name.strip() not in ('CENSUS_API_KEY','SOCRATA_APP_TOKEN'):continue
        value=value.strip()
        if len(value)>=2 and value[0]==value[-1] and value[0] in ('"',"'"):value=value[1:-1]
        if value:os.environ.setdefault(name.strip(),value)
