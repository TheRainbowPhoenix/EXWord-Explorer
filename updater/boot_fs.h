#ifndef BOOT_FS_H
#define BOOT_FS_H
typedef unsigned char u8;
typedef unsigned short u16;
typedef unsigned int u32;
#define BOOT_PATH_MAX 120
#define BOOT_DATA_MAX 2048
int boot_valid_path(const char *p);
int boot_findfirst(const char *,int *,char *,unsigned long *);
int boot_findnext(int,char *,unsigned long *);
int boot_findclose(int);
int boot_open(const char *,int);
int boot_close(int);
int boot_size(int);
int boot_seek(int,int,int);
int boot_read(int,void *,int);
int boot_create(const char *,int);
int boot_write(const char *,int,const void *,int);
int boot_delete(const char *);
void boot_usb_start(void);
void boot_usb_poll(void);
#endif
