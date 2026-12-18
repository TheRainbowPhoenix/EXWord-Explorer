/* Compile the real Explorer filesystem code against a deterministic native
   ABI mock. The physical NAND stack usage is addressed separately by
   borrowing the UI directory window in USB dispatch. */
#include "explorer_fs.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>

static int first_calls, next_calls, closes, cursor, mode;
static char observed[EX_PATH_MAX+4];
static ex_entry_t rows[EX_ROWS];

static int emit(char *name, unsigned long *kind) {
    if(mode==2 && cursor>0) return -16;
    if(cursor>=23) return -16;
    if(mode==3) { strcpy(name,"same"); *kind=1; return 0; }
    snprintf(name,512,"entry%02d.txt",cursor);
    *kind=cursor%2 ? 1 : 5;
    return mode==1 ? 1 : 0;
}
int exword_sys_findfirst(const char *p,int *h,char *n,unsigned long *k) {
    first_calls++; snprintf(observed,sizeof observed,"%s",p);
    *h=7; cursor=0; return emit(n,k);
}
int exword_sys_findnext(int h,char *n,unsigned long *k) {
    assert(h==7); next_calls++; cursor++; return emit(n,k);
}
int exword_sys_findclose(int h) { assert(h==7); closes++; return 0; }
int exword_sys_close(int h) { (void)h; assert(!"unexpected file close"); return -1; }

int main(void) {
    ex_fs_usb_mode(1);
    /* Legacy successful positive native status remains accepted. */
    mode=1;
    assert(ex_list("\\\\drv0",0,rows)==23);
    assert(!strcmp(observed,"\\\\drv0\\*"));
    assert(rows[0].is_dir && !strcmp(rows[0].name,"entry00.txt"));
    assert(!rows[1].is_dir && !strcmp(rows[19].name,"entry19.txt"));
    assert(ex_list_window("\\\\drv0",20,23,rows)==23);
    assert(!strcmp(rows[0].name,"entry20.txt"));
    assert(!strcmp(rows[2].name,"entry22.txt"));
    assert(ex_list("\\\\data0",0,rows)==23);
    assert(!strcmp(observed,"\\\\data0\\*"));
    assert(closes==3);
    int prior=first_calls;
    assert(ex_list("\\\\data1",0,rows)==EX_FS_UNAVAILABLE);
    assert(ex_list("\\\\data2",0,rows)==EX_FS_UNAVAILABLE);
    assert(first_calls==prior);
    /* SD wildcard must cover files with extensions, not just folders. */
    mode=0;
    assert(ex_list("\\\\crd0",0,rows)==23);
    assert(!strcmp(observed,"\\\\crd0\\*.*"));
    assert(ex_list("\\\\crd0\\CASIO",0,rows)==23);
    assert(!strcmp(observed,"\\\\crd0\\CASIO\\*.*"));
    assert(ex_list("\\\\crd0\\",0,rows)==23);
    assert(!strcmp(observed,"\\\\crd0\\*.*"));
    mode=3;
    assert(ex_list("\\\\crd0",0,rows)==EX_FS_ENUM_STALLED);
    assert(closes==7);
    ex_fs_usb_mode(0);
    puts("Standard/SD path, native status, paging and absent-volume tests passed");
    return 0;
}
