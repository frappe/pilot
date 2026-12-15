import sys,shutil,subprocess,os
from pathlib import Path
from types import SimpleNamespace as NS
mode,phase=sys.argv[1:]
root=Path.cwd()
sys.path.insert(0,str(root/mode))
from pilot.managers.python_assets import PythonAssetBuilder
from pilot.core.app.prebuilt_assets import PrebuiltAssets
from pilot.core.app.node_packages import NodePackages
src=root/('changed' if phase=='changed' else 'app')
dist=root/('dist2' if phase=='changed' else 'dist')
bench=root/('server-'+mode)
path=bench/'apps/frappe'
if phase=='fresh':
 path.mkdir(parents=True)
 (bench/'sites/assets').mkdir(parents=True)
 (bench/'sites/apps.txt').write_text('frappe\n')
 (path/'frappe/public').mkdir(parents=True)
if phase!='repeat':
 for f in ['package.json','yarn.lock','.yarnrc','.npmrc','pyproject.toml']:
  if (src/f).exists():shutil.copy2(src/f,path/f)
 for d in ['locale','gettext']:shutil.copytree(src/'frappe'/d,path/'frappe'/d,dirs_exist_ok=True)
commit=next(dist.glob('*.sha256')).name.split('-')[1].split('.')[0]
b=NS(path=bench,apps_path=bench/'apps',sites_path=bench/'sites',apps=lambda:[app])
app=NS(module_name='frappe',path=path,bench=b,config=NS(name='frappe'),is_linked=False,has_source_changes=False,has_studio_apps=False,has_page_islands=False,installed_hash=commit)
PrebuiltAssets.release_url=dist.as_uri()
original=PrebuiltAssets._download
def trace(url,path):
 result=original(url,path)
 print('RELEASE',path.name,path.stat().st_size)
 return result
PrebuiltAssets._download=staticmethod(trace)
PythonAssetBuilder(NS(bench=b)).build_app_assets(app)
assert NodePackages(path).is_installed
assert len(list((bench/'sites/assets/locale').rglob('*.mo')))==41 if mode=='repo' else True
print('OK',mode,phase)
