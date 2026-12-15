from pathlib import Path
import subprocess,gettext,sys
m,s=sys.argv[1:]
root=Path('server-'+m)
path=root/'apps/frappe'
subprocess.run(['node','-e',"require('socket.io');require('esbuild').transformSync('let x=2')"+(";if(!require('is-odd')(3))process.exit(1)" if s=='changed' else '')],cwd=path,check=True)
if s=='changed':
 assert any('pilot-test-v2' in f.read_text() for f in (path/'frappe/public/dist').rglob('desk.bundle.*.js'))
 if m=='repo':
  assert gettext.translation('frappe',str(root/'sites/assets/locale'),['de']).gettext('Pilot test v2')=='Pilot Test zwei'
print('validated',m,s)
