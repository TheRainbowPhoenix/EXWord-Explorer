/* SH7305 USB function controller in polled mode. The test-menu module
 * cannot initialize gint's D01 world-switch runtime. Use its wire format,
 * but own the two USB pipes, so no add-in syscalls are needed.
 */
#include "boot_fs.h"
#define U16(o) (*(volatile u16 *)(0xa4d80000u+(o)))
#define U8(o) (*(volatile u8 *)(0xa4d80000u+(o)))
#define M16(a) (*(volatile u16 *)(a))
#define M32(a) (*(volatile u32 *)(a))
#define PIPECTR(p) (0x70+2*((p)-1))
#define OUT 1
#define IN 2
#define MAXP 64
#define HEADER 44
#define RXMAX (HEADER+14+BOOT_PATH_MAX+BOOT_DATA_MAX)
#define TXMAX (HEADER+12+BOOT_DATA_MAX)
static u8 rx[RXMAX],tx[TXMAX];
static unsigned rxlen,txlen,txpos,expect;
static int configured,txwaiting,txzero,discarding;
static const u8 device[]={18,1,0x00,0x02,0,0,0,64,0xcf,0x07,0x02,0x61,0x01,0x00,0,0,0,1};
static const u8 config[]={9,2,32,0,1,1,0,0xc0,50,
    9,4,0,0,2,0xff,0x77,0,0,
    7,5,0x81,2,64,0,1,7,5,0x02,2,64,0,1};
static const u8 str0[]={4,3,9,4};
static u16 le16(const u8 *p){return (u16)(p[0]|(p[1]<<8));}
static u32 le32(const u8 *p){return (u32)p[0]|((u32)p[1]<<8)|((u32)p[2]<<16)|((u32)p[3]<<24);}
static void put32(u8 *p,u32 v){for(int i=0;i<4;i++){p[i]=(u8)v;v>>=8;}}
static void cp(u8 *d,const u8 *s,unsigned n){while(n--)*d++=*s++;}
static unsigned len(const char *p){unsigned i=0;while(p[i])i++;return i;}
static int match(const u8 *p,const char *s)
{
    unsigned i=0;for(;s[i];i++)if(p[i]!=(u8)s[i])return 0;
    for(;i<16;i++)if(p[i])return 0;
    return 1;
}
static void reset_stream(void){rxlen=expect=txlen=txpos=0;txwaiting=txzero=discarding=0;}
static void reply(u32 id,int rc,u32 total,unsigned n)
{
    for(unsigned i=0;i<HEADER;i++)tx[i]=0;
    put32(tx,0x100);put32(tx+4,12+n);put32(tx+8,2048);
    cp(tx+12,(const u8 *)"exfs",4);cp(tx+28,(const u8 *)"resp",4);
    put32(tx+HEADER,id);put32(tx+HEADER+4,(u32)rc);put32(tx+HEADER+8,total);
    txlen=HEADER+12+n;txpos=0;txwaiting=0;txzero=(txlen%MAXP)==0;
}
static void handle(void)
{
    const u8 *p=rx+HEADER;
    unsigned size=expect-HEADER;
    u32 id=size>=4?le32(p):0,off,total=0;
    unsigned amount,plen,remain,n=0;
    int rc=-2;
    char path[BOOT_PATH_MAX];
    u8 *body=tx+HEADER+12;
    if(size<14){reply(id,rc,0,0);return;}
    off=le32(p+4);amount=le16(p+8);plen=le16(p+10);
    if(!plen||plen>=sizeof path||plen>size-14){reply(id,rc,0,0);return;}
    for(unsigned i=0;i<plen;i++){if(!p[14+i]){reply(id,rc,0,0);return;}path[i]=(char)p[14+i];}
    path[plen]=0;remain=size-14-plen;
    if(!boot_valid_path(path)){reply(id,-3,0,0);return;}
    if(p[12]==8 && !remain){cp(body,(const u8 *)"EXFS/1",6);n=6;rc=0;}
    else if(p[12]==9 && !remain && !amount && off<=0x7fffffffu)rc=0;
    else if(p[12]==1 && !remain && off<=0x7fffffffu){
        char pat[BOOT_PATH_MAX+4],name[512],prev[512];
        unsigned l=len(path),scanned=0;int h=-1;unsigned long kind=0;
        cp((u8 *)pat,(const u8 *)path,l);cp((u8 *)pat+l,(const u8 *)"\\*.*",5);
        name[0]=prev[0]=0;
        rc=boot_findfirst(pat,&h,name,&kind);
        if(rc==0&&h>=0){
            do{
                name[511]=0;unsigned m=len(name);
                if(!m||++scanned>65536){rc=-34;break;}
                unsigned i=0;while(prev[i]&&prev[i]==name[i])i++;
                if(scanned>1&&prev[i]==name[i]){rc=-34;break;}
                cp((u8 *)prev,(const u8 *)name,m+1);
                if(!(name[0]=='.'&&(!name[1]||(name[1]=='.'&&!name[2])))){
                    if(total>=off && m<=255 && n+m+2<=BOOT_DATA_MAX){
                        body[n++]=(kind==5);body[n++]=(u8)m;
                        cp(body+n,(const u8 *)name,m);n+=m;
                    }
                    total++;
                }
                name[0]=0;rc=boot_findnext(h,name,&kind);
            }while(!rc);
            int close=boot_findclose(h);
            if(rc==-16||rc==-1)rc=close<0?close:0;
        }else if(rc==-16||rc==-1)rc=0;
        else if(rc==0)rc=-5;
    }else if((p[12]==2||p[12]==7)&&!remain&&off<=0x7fffffffu){
        int h=boot_open(path,1);
        rc=h;
        if(h>=0){
            int s=boot_size(h);rc=s<0?s:0;
            if(s>=0){
                total=(u32)s;
                if(p[12]==2&&off<total){
                    if(amount>BOOT_DATA_MAX)amount=BOOT_DATA_MAX;
                    if(amount>total-off)amount=total-off;
                    rc=boot_seek(h,(int)off,0);
                    if(rc>=0){rc=boot_read(h,body,(int)amount);if(rc>=0){if((unsigned)rc<=amount){n=(unsigned)rc;rc=0;}else rc=-2;}}
                }
            }
            int close=boot_close(h);if(rc>=0&&close<0)rc=close;
        }
    }else if(p[12]==3 && !remain)rc=boot_create(path,p[13]&1);
    else if(p[12]==4 && amount<=BOOT_DATA_MAX&&remain==amount&&off<=0x7fffffffu-amount){
        rc=boot_write(path,(int)off,p+14+plen,(int)amount);
        if(rc==(int)amount)rc=0;else if(rc>=0)rc=-1;
    }else if(p[12]==5||p[12]==6)rc=-33;
    if(rc<0)n=0;
    reply(id,rc,total,n);
}
static void packet(const u8 *p,unsigned n)
{
    if(discarding){if(n<MAXP)discarding=0;return;}
    if(!n)return;
    if(rxlen+n>RXMAX){rxlen=expect=0;discarding=(n==MAXP);return;}
    cp(rx+rxlen,p,n);rxlen+=n;
    if(!expect&&rxlen>=HEADER){
        unsigned size=le32(rx+4);
        if(le32(rx)!=0x100||!match(rx+12,"exfs")||!match(rx+28,"req")||size>RXMAX-HEADER){
            rxlen=0;discarding=(n==MAXP);return;
        }
        expect=HEADER+size;
    }
    if(expect&&rxlen>=expect){
        if(rxlen==expect)handle();
        rxlen=expect=0;
    }
}
static void pipe_init(unsigned pipe,unsigned ep,int input)
{
    U16(PIPECTR(pipe))=0;
    U16(0x64)=(u16)pipe;U16(0x68)=(u16)(0x4000|(input?0x10:0)|ep);
    U16(0x6a)=(u16)(8+(pipe-1)*8);U16(0x6c)=MAXP;U16(0x6e)=0;U16(0x64)=0;
    U16(PIPECTR(pipe))=0x200;U16(PIPECTR(pipe))=0;U16(PIPECTR(pipe))=0x100;
    U16(PIPECTR(pipe))=1;
}
static int fifo_ready(unsigned ctr)
{
    for(unsigned i=0;i<20000;i++)if(U16(ctr)&0x2000)return 1;
    return 0;
}
static void control_write(const u8 *p,unsigned n)
{
    U16(0x20)=0x0120;
    if(!fifo_ready(0x22))return;
    for(unsigned i=0;i<n;i++)U8(0x14)=p[i];
    U16(0x22)=0x8000;U16(0x60)=1;
}
static void setup(void)
{
    u16 req=U16(0x54),val=U16(0x56),length=U16(0x5a);
    unsigned type=req&255,code=req>>8,n=0;
    const u8 *d=0;
    static const u8 zeros[2]={0,0};
    U16(0x40)=(u16)~8u;
    if(type==0x80&&code==6){
        if((val>>8)==1){d=device;n=sizeof device;}
        else if((val>>8)==2){d=config;n=sizeof config;}
        else if(val==0x300){d=str0;n=sizeof str0;}
    }else if((type==0x80||type==0x81||type==0x82)&&code==0){d=zeros;n=2;}
    else if(type==0x80&&code==8){static u8 c;c=(u8)configured;d=&c;n=1;}
    else if(type==0&&code==9&&val<=1){
        configured=val;reset_stream();
        if(configured){pipe_init(OUT,2,0);pipe_init(IN,1,1);U16(0x36)=1u<<OUT;}
        else{U16(PIPECTR(OUT))=0;U16(PIPECTR(IN))=0;}
        U16(0x60)=1;
    }else if((type==0&&code==5)||(type==1&&code==11)||(type==2&&code==1))U16(0x60)=1;
    else {U16(0x60)=2;return;}
    if(d)control_write(d,length<n?length:n);
    else if(type&0x80){U16(0x60)=2;return;}
    U16(0x60)|=4;
}
void boot_usb_start(void)
{
    configured=0;reset_stream();
    /* The USB IRQ is masked: polling must own its status registers. */
    (*(volatile u8 *)0xa40800a4u)=0x02;
    M16(0xa4050180u)&=(u16)~0x00c0;M16(0xa4050182u)&=(u16)~0xc000;
    M32(0xa4150014u)&=~0x100u;
    for(volatile unsigned i=0;i<1000000;i++)__asm__ volatile("nop");
    M32(0xa4150038u)&=~0x100000u;M16(0xa40501d4u)=0x600;
    U16(0x00)=0x400;U16(0x02)=5;U16(0xc2)=0x20;
    U16(0x5c)=0;U16(0x5e)=64;U16(0x36)=0;U16(0x3a)=0;
    U16(0x46)=0;U16(0x4a)=0;U16(0x40)=0;
    U16(0x30)=0x9d00;U16(0x00)=0x411;
}
void boot_usb_poll(void)
{
    u16 st=U16(0x40);
    if(st&0x1000){
        U16(0x40)=(u16)~0x1000u;
        if(((st>>4)&7)<3){configured=0;reset_stream();}
    }
    if(st&0x0800){U16(0x40)=(u16)~0x0800u;if(st&8)setup();}
    if(!configured)return;
    if(txwaiting && (U16(0x4a)&(1u<<IN))){
        U16(0x4a)=(u16)~(1u<<IN);txwaiting=0;
        if(txpos==txlen&&!txzero){txlen=txpos=0;}
    }
    if(txlen&&!txwaiting){
        unsigned n=txlen-txpos;if(n>MAXP)n=MAXP;
        U16(0x2c)=0x0100|IN;
        if(!fifo_ready(0x2e))return;
        U16(0x3a)=1u<<IN;
        for(unsigned i=0;i<n;i++)U8(0x1c)=tx[txpos+i];
        if(n<MAXP)U16(0x2e)=0x8000;
        if(!n)txzero=0;
        U16(PIPECTR(IN))=1;txpos+=n;txwaiting=1;
    }
    if(!txlen && (U16(0x46)&(1u<<OUT))){
        u8 buf[MAXP];unsigned n;
        U16(0x46)=(u16)~(1u<<OUT);U16(0x28)=0x0100|OUT;
        if(!fifo_ready(0x2a))return;
        n=U16(0x2a)&0xfff;
        if(n<=MAXP){for(unsigned i=0;i<n;i++)buf[i]=U8(0x18);packet(buf,n);}
        else{U16(0x2a)=0x4000;reset_stream();}
        if(!n)U16(0x2a)=0x4000;
        U16(PIPECTR(OUT))=1;
    }
}
