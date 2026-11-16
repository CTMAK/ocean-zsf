"""Install the prepared Storage release only after the rollout window is approved."""
import json, os, pathlib, re, shutil, sqlite3, subprocess, sys, tarfile, time
archive, revision = sys.argv[1:]
assert re.fullmatch(r'[0-9a-f]{40}', revision)
app=pathlib.Path('/opt/ocean-zfs');tag='20261116-files-'+revision[:8]
release=pathlib.Path('/opt/ocean-zfs-release-'+tag);backup=pathlib.Path('/opt/ocean-zfs-rollback-'+tag)
config=json.loads(pathlib.Path('/etc/ocean-zfs/server.json').read_text());database=pathlib.Path(config['database'])
with sqlite3.connect('file:'+str(database)+'?mode=ro',uri=True) as db:
    active=db.execute('SELECT count(*) FROM grants WHERE active=1 AND expires>?',(time.time(),)).fetchone()[0]
    if active: raise SystemExit('Active Storage grants exist. Finish sessions before installing this release.')
release.mkdir()
with tarfile.open(archive) as package: package.extractall(release,filter='data')
assert (release/'DEPLOY_REVISION').read_text().strip()==revision
shutil.copytree(app,backup,symlinks=True)
backups=pathlib.Path('/var/backups/ocean-zfs');backups.mkdir(mode=0o700,exist_ok=True);backups.chmod(0o700)
metadata=backups/(tag+'.sqlite3')
# Source and metadata backup, no rollback of user datasets.
with sqlite3.connect('file:'+str(database)+'?mode=ro',uri=True) as db, sqlite3.connect(metadata) as out: db.backup(out)
metadata.chmod(0o600)
subprocess.run(['systemctl','stop','ocean-zfs'],check=True)
try:
    subprocess.run(['rsync','-a',str(release)+'/',str(app)+'/'],check=True)
    (app/'REVISION').write_text(revision+'\n')
    subprocess.run(['systemctl','start','ocean-zfs'],check=True)
    sys.path.insert(0,str(app))
    from ocean_zfs.client import Client
    credentials=json.loads(pathlib.Path('/etc/ocean-zfs/clients/backend.json').read_text())
    for _ in range(30):
        try:
            result=Client(**credentials).call('ready')
            assert result['capabilities']['file_changes']=='cursor-v1'
            print('Storage file changes release ready');break
        except Exception: time.sleep(1)
    else: raise RuntimeError('Storage readiness failed')
except BaseException:
    subprocess.run(['systemctl','stop','ocean-zfs'],check=True)
    subprocess.run(['rsync','-a',str(backup)+'/',str(app)+'/'],check=True)
    subprocess.run(['systemctl','start','ocean-zfs'],check=True)
    raise
