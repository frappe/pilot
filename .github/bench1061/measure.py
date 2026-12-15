import subprocess,psutil,time,sys
t=time.monotonic()
p=subprocess.Popen(sys.argv[1:]);q=psutil.Process(p.pid);peak=0
while p.poll() is None:
 try:peak=max(peak,sum(x.memory_info().rss for x in [q,*q.children(recursive=True)]))
 except psutil.Error:pass
 time.sleep(.02)
print('RESULT',p.returncode,round(time.monotonic()-t,2),round(peak/1e6,2))
sys.exit(p.returncode)
