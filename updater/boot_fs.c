/* Native boot/test-menu filesystem ABI. No add-in mapping is assumed.
 * The ROM fingerprint is deliberately identical to the validated D01
 * compatibility path. Unknown ROMs remain USB-capable but report -33.
 */
#include "boot_fs.h"
#define NATIVE ((volatile const u32 *)0x801389f0u)
static int same(const char *s,const char *t)
{
    while(*t && *s==*t){s++;t++;}
    return !*t && (!*s || *s=='\\');
}
int boot_valid_path(const char *p)
{
    if(!p||p[0]!='\\'||p[1]!='\\')return 0;
    const char *q=p+2;
    if(!same(q,"crd0")&&!same(q,"sys0")&&!same(q,"drv0")&&
       !same(q,"data0")&&!same(q,"data1")&&!same(q,"data2")&&
       !same(q,"crd1")&&!same(q,"crd2"))return 0;
    unsigned n=0,part=0;
    for(;*q;q++,n++){
        if(n>=BOOT_PATH_MAX-4 || (u8)*q<32 || *q=='/' || *q=='*' || *q=='?')return 0;
        if(*q=='\\'){
            if(!part)return 0;
            part=0;
            if(q[1]=='.' && (!q[2]||q[2]=='\\'||(q[2]=='.'&&(!q[3]||q[3]=='\\'))))return 0;
        }else part++;
    }
    return part!=0;
}
static int verified(void)
{
    u32 e=*(volatile const u32 *)0xfd800334u;
    if(e!=0x80024860u&&e!=0xa0024860u)return 0;
    volatile const u32 *c=(volatile const u32 *)e;
    if(c[0]!=0xd2024008u||c[1]!=0x002e402bu||c[2]!=0x00090000u||c[3]!=0x801389f0u)return 0;
    return NATIVE[4]==0x8004025cu&&NATIVE[5]==0x80040370u&&NATIVE[6]==0x80040404u&&
        NATIVE[7]==0x80040490u&&NATIVE[8]==0x8004058cu&&NATIVE[9]==0x80040630u&&
        NATIVE[10]==0x8004075cu&&NATIVE[12]==0x800408a8u&&NATIVE[13]==0x80040934u&&
        NATIVE[14]==0x80040a00u&&NATIVE[15]==0x80040af2u;
}
static int allowed(const char *p)
{
    if(!verified()||!p||p[0]!='\\'||p[1]!='\\')return 0;
    return same(p+2,"crd0")||same(p+2,"sys0")||same(p+2,"drv0")||same(p+2,"data0");
}
/* Restrict mutations to the card's CASIO directory, never the updater,
 * system volumes or unknown NOR layouts. No flash write commands.
 */
static int writable(const char *p)
{
    return boot_valid_path(p)&&allowed(p)&&same(p+2,"crd0\\CASIO")&&p[12]=='\\'&&p[13];
}
typedef struct {u32 size;u16 kind,flags;u32 length;u8 date[8];u32 address,reserved;} info_t;
_Static_assert(sizeof(info_t)==28,"native ABI");
#define CALL(i,type) ((type)(unsigned long)NATIVE[i])
/* Native SD calls depend on firmware timing; leave IRQs as configured by
 * the loader, except the USB IRQ itself, which the polling driver masks.
 */
int boot_findfirst(const char *p,int *h,char *out,unsigned long *kind)
{
    if(!allowed(p))return -33;
    info_t info={.size=sizeof info};
    int r=CALL(4,int(*)(const char*,int*,char*,info_t*))(p,h,out,&info);
    if(!r)*kind=info.kind;
    return r;
}
int boot_findnext(int h,char *out,unsigned long *kind)
{
    if(!verified())return -33;
    info_t info={.size=sizeof info};
    int r=CALL(5,int(*)(int,char*,info_t*))(h,out,&info);
    if(!r)*kind=info.kind;
    return r;
}
int boot_findclose(int h){return verified()?CALL(6,int(*)(int))(h):-33;}
int boot_open(const char *p,int mode)
{
    if(!boot_valid_path(p)||!allowed(p)||(mode!=1&&!writable(p)))return -33;
    return CALL(7,int(*)(const char*,int))(p,mode);
}
int boot_close(int h){return verified()?CALL(13,int(*)(int))(h):-33;}
int boot_size(int h){return verified()?CALL(12,int(*)(int))(h):-33;}
int boot_seek(int h,int off,int origin)
{
    if(!verified()||off<0||origin!=0)return -2;
    return CALL(10,int(*)(int,u32))(h,(u32)off);
}
int boot_read(int h,void *buf,int n)
{
    if(!verified()||n<0)return -2;
    return CALL(8,int(*)(int,void*,u32,int))(h,buf,(u32)n,-1);
}
int boot_create(const char *p,int dir)
{
    if(!writable(p))return -33;
    return CALL(14,int(*)(const char*,int))(p,dir?5:1);
}
int boot_write(const char *p,int off,const void *buf,int n)
{
    if(!writable(p)||off<0||n<0||n>BOOT_DATA_MAX)return -33;
    int h=boot_open(p,3);
    if(h<0)return h;
    /* FAT File_Write appends itself; explicit File_Seek on a zero-length
     * file reads an uninitialised firmware error out-parameter. Require
     * sequential offsets instead of issuing that seek. */
    int size=boot_size(h);
    int rc=size<0?size:(size==off?0:-2);
    if(rc==0){
        rc=CALL(9,int(*)(int,const void*,int))(h,buf,n);
        /* Native success return can be the resulting file position rather
         * than the count written. Check the actual length before closing. */
        if(rc>=0){
            int after=boot_size(h);
            rc=after<0?after:(after==off+n?n:-1);
        }
    }
    int end=boot_close(h);
    if(rc>=0&&end<0)return end;
    return rc;
}
int boot_delete(const char *p)
{
    /* No destructive operations in the experimental boot transport. */
    (void)p;return -33;
}
