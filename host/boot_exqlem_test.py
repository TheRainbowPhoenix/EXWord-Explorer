"""Disposable SD/ROM ExQlem integration test.

Requires the supplied ROM, the actual updater CI binary, and ExQlem.
Creates its own FAT16 card fixture; all writes are to that card.
Use a diagnostic ROM only if the physical test-menu key chord cannot be
reached; never modify a user's actual flash/dump.
"""
import argparse, io, json, os, socket, struct, subprocess, threading, time
from pathlib import Path
from exqlem_transport import ExQlemUSB
from exfs import Filesystem, RemoteError
from bridge import TFTPServer

def make_sd(out, updater):
    s=512;start=2048;total=131072;count=total-start;spc=4;fat_sectors=128
    img=bytearray(total*s)
    def u16(o,v):struct.pack_into('<H',img,o,v)
    def u32(o,v):struct.pack_into('<I',img,o,v)
    img[446:462]=struct.pack('<B3sB3sII',0,b'\0\2\0',6,b'\xfe\xff\xff',start,count);img[510:512]=b'\x55\xaa'
    b=start*s;img[b:b+3]=b'\xeb\x3c\x90';img[b+3:b+11]=b'MSDOS5.0';u16(b+11,512);img[b+13]=spc;u16(b+14,1);img[b+16]=2;u16(b+17,512);img[b+21]=0xf8;u16(b+22,fat_sectors);u16(b+24,63);u16(b+26,255);u32(b+28,start);u32(b+32,count);img[b+36]=0x80;img[b+38]=0x29;u32(b+39,1234);img[b+43:b+54]=b'EXWORDTEST ';img[b+54:b+62]=b'FAT16   ';img[b+510:b+512]=b'\x55\xaa'
    fa=b+s;root=fa+2*fat_sectors*s;data=root+32*s;clsize=spc*s
    fat=bytearray(fat_sectors*s);struct.pack_into('<HH',fat,0,0xfff8,0xffff)
    nextc=2
    def alloc(contents):
        nonlocal nextc
        n=max(1,(len(contents)+clsize-1)//clsize);c=nextc;nextc+=n
        for i in range(n):struct.pack_into('<H',fat,(c+i)*2,c+i+1 if i<n-1 else 0xffff)
        pos=data+(c-2)*clsize;img[pos:pos+len(contents)]=contents
        return c,pos
    def ent(pos,name,attr,c,size=0):
        assert len(name)==11
        img[pos:pos+11]=name;img[pos+11]=attr;u16(pos+26,c);u32(pos+28,size)
    p=Path(updater).read_bytes();c,_=alloc(p);ent(root,b'UPDADN2 BIN',32,c,len(p))
    p=b'ROOT TEST 123\n';c,_=alloc(p);ent(root+32,b'ROOT    TXT',32,c,len(p))
    d,pos=alloc(b'');ent(root+64,b'CASIO      ',16,d);ent(pos,b'.          ',16,d);ent(pos+32,b'..         ',16,0)
    p=bytes(range(256))*9+b'end';c,_=alloc(p);ent(pos+64,b'SAMPLE  BIN',32,c,len(p))
    img[fa:fa+len(fat)]=fat;img[fa+len(fat):fa+2*len(fat)]=fat
    Path(out).write_bytes(img)
    return p

def tftp_rrq(addr,path):
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
        s.settimeout(20);s.sendto(b'\0\1'+path.encode()+b'\0octet\0',addr)
        out=bytearray();block=1
        while True:
            d,peer=s.recvfrom(1024)
            assert d[:2]==b'\0\3',d
            assert struct.unpack_from('!H',d,2)[0]==block,d
            out.extend(d[4:]);s.sendto(b'\0\4'+d[2:4],peer)
            if len(d)<516:return bytes(out)
            block+=1
def tftp_wrq(addr,path,content):
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
        s.settimeout(30);s.sendto(b'\0\2'+path.encode()+b'\0octet\0',addr)
        ack,peer=s.recvfrom(1024);assert ack==b'\0\4\0\0',ack
        for i in range(len(content)//512+1):
            block=i+1;chunk=content[i*512:(i+1)*512]
            s.sendto(struct.pack('!HH',3,block)+chunk,peer)
            ack,_=s.recvfrom(1024);assert ack==struct.pack('!HH',4,block),ack

def main():
    ap=argparse.ArgumentParser()
    for arg in ('qemu','rom','updater','work'):ap.add_argument('--'+arg,required=True,type=Path)
    opt=ap.parse_args();work=opt.work.resolve();work.mkdir(parents=True,exist_ok=True)
    expected=make_sd(work/'sd.img',opt.updater)
    (work/'store'/'DRV0').mkdir(parents=True,exist_ok=True);(work/'store'/'DATA0').mkdir(exist_ok=True)
    # Reserve two loopback endpoints before process startup.
    def port():
        with socket.socket() as s:s.bind(('127.0.0.1',0));return s.getsockname()[1]
    qport,uport=port(),port()
    cmd=[str(opt.qemu.resolve()),'-M',f'exword,rom={opt.rom.resolve()},fsmirror={work}/store,sd={work}/sd.img,usbbridge=usb',
        '-chardev',f'socket,id=usb,host=127.0.0.1,port={uport},server=on,wait=off',
        '-qmp',f'tcp:127.0.0.1:{qport},server=on,wait=off','-net','none','-display','none','-monitor','none']
    with (work/'qemu.log').open('w') as log:
        proc=subprocess.Popen(cmd,stdout=log,stderr=log)
        try:
            for i in range(100):
                try:q=socket.create_connection(('127.0.0.1',qport),1);break
                except OSError:
                    if proc.poll() is not None:raise RuntimeError('QEMU stopped')
                    time.sleep(.1)
            else:raise RuntimeError('QMP unavailable')
            with q,q.makefile('rw') as stream:
                stream.readline()
                def qmp(cmd,**args):
                    stream.write(json.dumps({'execute':cmd,'arguments':args})+'\n');stream.flush()
                    while True:
                        r=json.loads(stream.readline())
                        if 'error'in r:raise RuntimeError(r)
                        if 'return'in r:return r['return']
                qmp('qmp_capabilities')
                def key(k):qmp('human-monitor-command',**{'command-line':f'sendkey {k} 120'});time.sleep(.35)
                def screenshot(name):qmp('screendump',filename=str(work/name))
                time.sleep(3);screenshot('menu.ppm')
                # Diagnostic ROM enters main test menu; select item 8 OS UPDATE.
                for i in range(8):key('down')
                key('ret');time.sleep(3);screenshot('updater.ppm')
                for i in range(8):key('down')
                key('ret');time.sleep(1);screenshot('usb.ppm')
                usb=ExQlemUSB(('127.0.0.1',uport),timeout=10)
                try:
                    print('descriptors',*(x.hex() for x in usb.connect()),flush=True)
                    fs=Filesystem(usb);assert fs.ping();print('EXFS PING passed',flush=True)
                    for volume in ('data1','data2','crd1','crd2'):
                        try:fs.list('/'+volume)
                        except RemoteError as e:assert e.status==-33,e
                        else:raise AssertionError('Unexpected optional volume '+volume)
                    assert fs.ping();print('Unavailable volumes rejected; USB still responsive',flush=True)
                    root=fs.list('/crd0');print('SD root',root,flush=True)
                    listing=fs.list('/crd0/CASIO');print('CASIO list',listing,flush=True)
                    assert any(x[1].upper()=='SAMPLE.BIN' for x in listing)
                    out=io.BytesIO();fs.download('/crd0/CASIO/SAMPLE.BIN',out)
                    assert out.getvalue()==expected;print('EXFS read verified',flush=True)
                    with TFTPServer(('127.0.0.1',0),fs,allow_write=True) as server:
                        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
                        try:
                            addr=server.server_address
                            names=tftp_rrq(addr,'/crd0/CASIO/.exword-list')
                            assert b'SAMPLE.BIN' in names.upper();print('TFTP LIST',names,flush=True)
                            assert tftp_rrq(addr,'/crd0/CASIO/SAMPLE.BIN')==expected
                            print('TFTP read verified',flush=True)
                            payload=b'EXQLEM TFTP WRITE\n'*150
                            tftp_wrq(addr,'/crd0/CASIO/WRITE.TXT',payload)
                            assert tftp_rrq(addr,'/crd0/CASIO/WRITE.TXT')==payload
                            print('TFTP write/readback verified',flush=True)
                        finally:server.shutdown();thread.join()
                finally:usb.close()
        finally:
            proc.terminate();proc.wait(timeout=10)
    # Check that bytes really persisted on the SD card, not merely in RAM.
    # This geometry is the exact disposable fixture made in make_sd().
    img=(work/'sd.img').read_bytes()
    fa=(2048+1)*512;root=fa+256*512;data=root+32*512
    def entries(pos):
        for i in range(pos,pos+2048,32):
            e=img[i:i+32]
            if not e[0]:break
            if e[0]!=0xe5 and e[11]!=15:
                yield e[:11],struct.unpack_from('<H',e,26)[0],struct.unpack_from('<I',e,28)[0]
    directory=next(c for name,c,_ in entries(root) if name==b'CASIO      ')
    cluster,size=next((c,n) for name,c,n in entries(data+(directory-2)*2048) if name==b'WRITE   TXT')
    out=bytearray();seen=set()
    while 2<=cluster<0xfff8:
        assert cluster not in seen;seen.add(cluster)
        start=data+(cluster-2)*2048;out.extend(img[start:start+2048])
        cluster=struct.unpack_from('<H',img,fa+cluster*2)[0]
    assert size==len(payload) and out[:size]==payload
    print('Independent FAT16 persisted write verified',size,flush=True)
if __name__=='__main__':main()
