#include "explorer_fs.h"
#include <gint/exword.h>
#include <gint/gint.h>
#include <string.h>
#include <stdio.h>

/* All native EX-word filesystem calls run in the OS world, never while
   gint has installed its own interrupt handlers. */
#define EX_FILE 1
#define EX_DIRECTORY 5
#define EX_READ_ONLY 1
#define EX_WRITE_ONLY 2
#define EX_READ_WRITE 3

/* RC10/AC10 ROM compatibility: only use the low-level File API and RAM
 * layout when the live dispatcher and native entry points match the
 * verified dump. Never jump to guessed addresses on other firmware.
 * P1 and P2 aliases refer to the same physical ROM. */
static const volatile uint32_t *verified_file_table(void)
{
#ifdef __sh__
    uintptr_t entry = *(volatile const uint32_t *)0xfd800334u;
    if(entry != 0x80024860u && entry != 0xa0024860u) return NULL;
    const volatile uint32_t *code = (const volatile uint32_t *)entry;
    if(code[0] != 0xd2024008u || code[1] != 0x002e402bu ||
       code[2] != 0x00090000u || code[3] != 0x801389f0u) return NULL;
    const volatile uint32_t *table = (const volatile uint32_t *)0x801389f0u;
    if(table[4] != 0x8004025cu || table[5] != 0x80040370u ||
       table[6] != 0x80040404u) return NULL;
    const volatile uint32_t *first = (const volatile uint32_t *)(uintptr_t)table[4];
    const volatile uint32_t *next = (const volatile uint32_t *)(uintptr_t)table[5];
    const volatile uint32_t *close = (const volatile uint32_t *)(uintptr_t)table[6];
    if(first[0] != 0x2fd62fe6u || first[1] != 0x4f227ff0u ||
       next[0] != 0x2fe64f22u || next[1] != 0x7ff41f62u ||
       close[0] != 0x2fe64f22u || close[1] != 0x7ffc4411u) return NULL;
    return table;
#else
    return NULL;
#endif
}

static int on_volume(const char *path, const char *volume)
{
    size_t n = strlen(volume);
    return path && path[0] == '\\' && path[1] == '\\' &&
        !strncmp(path+2, volume, n) &&
        (path[n+2] == 0 || path[n+2] == '\\');
}

/* data2 is a registered name, not a third implemented flash slot on the
 * verified firmware. Its index aliases another field in the OS capacity
 * array. data1 is optional: check the second slot before any native call.
 * Do not test absence by opening a path (that is precisely what can hang).
 * Unknown firmware is conservative by default, with a build-time opt-in. */
static int check_path(const char *path)
{
    int second = on_volume(path, "data1");
    int third = on_volume(path, "data2");
    if(!second && !third) return 0;
#ifdef __sh__
    if(verified_file_table()) {
        if(third) return EX_FS_UNAVAILABLE;
        if(!*(volatile const uint16_t *)0xfd800f7au ||
           !*(volatile const uint32_t *)0x8c008bf0u ||
           !*(volatile const uint32_t *)0x8c008bf8u ||
           !*(volatile const uint32_t *)0x8c008c00u ||
           !*(volatile const uint32_t *)0x8c008c08u)
            return EX_FS_UNAVAILABLE;
        return 0;
    }
#endif
#ifdef EXPLORER_ALLOW_UNVERIFIED_DATA_VOLUMES
    return 0;
#else
    return EX_FS_UNAVAILABLE;
#endif
}

/* The add-in BFile wrapper supplies a 0x14-byte record; the ROM filesystem
 * in this dump requires 0x1c bytes including the ROM address and reserved
 * word. Use the full record for sys0 and retain the standard API elsewhere.
 * Do not call the native table on an unidentified firmware. */
typedef struct {
    uint32_t size;
    uint16_t kind, flags;
    uint32_t length;
    uint8_t date[8];
    uint32_t rom_address, reserved;
} rom_info_t;
_Static_assert(sizeof(rom_info_t) == 0x1c, "ROM file info layout");

static int find_first(const volatile uint32_t *table, const char *pattern,
    int *handle, char *name, unsigned long *kind)
{
    if(!table) return exword_sys_findfirst(pattern,handle,name,kind);
    typedef int (*fn_t)(const char *, int *, char *, rom_info_t *);
    rom_info_t info = { .size = sizeof info };
    int rc = ((fn_t)(uintptr_t)table[4])(pattern,handle,name,&info);
    if(rc == 0) *kind = info.kind;
    return rc;
}
static int find_next(const volatile uint32_t *table, int handle,
    char *name, unsigned long *kind)
{
    if(!table) return exword_sys_findnext(handle,name,kind);
    typedef int (*fn_t)(int, char *, rom_info_t *);
    rom_info_t info = { .size = sizeof info };
    int rc = ((fn_t)(uintptr_t)table[5])(handle,name,&info);
    if(rc == 0) *kind = info.kind;
    return rc;
}
static int find_close(const volatile uint32_t *table, int handle)
{
    if(!table) return exword_sys_findclose(handle);
    typedef int (*fn_t)(int);
    return ((fn_t)(uintptr_t)table[6])(handle);
}

static int usb_active;
static int cached_fd=-1, cached_mode;
static char cached_path[EX_PATH_MAX];

/* Keep one USB file descriptor open across adjacent 2-KiB READ/WRITE RPCs.
   The native EX-word OS can seek this handle without reopening each chunk. */
static void close_cached(void)
{
    if(cached_fd>=0) exword_sys_close(cached_fd);
    cached_fd=-1;
    cached_path[0]=0;
}
static int open_native(const char *path, int mode, int reuse)
{
    if(!reuse) return exword_sys_open(path,mode);
    if(cached_fd>=0 && cached_mode==mode &&
        !strcmp(cached_path,path)) return cached_fd;
    close_cached();
    int fd=exword_sys_open(path,mode);
    if(fd>=0) {
        cached_fd=fd;
        cached_mode=mode;
        snprintf(cached_path,sizeof cached_path,"%s",path);
    }
    return fd;
}
static int close_native(int fd, int reuse)
{
    return reuse ? 0 : exword_sys_close(fd);
}
void ex_fs_usb_mode(int on)
{
    if(!on) close_cached();
    usb_active=on;
}
static int fs_invoke(gint_call_t action)
{
    /* Switching worlds restores USB hardware and disconnects the host. */
    return usb_active ? gint_call(action) : gint_world_switch(action);
}

int ex_join(char out[EX_PATH_MAX], const char *parent, const char *name)
{
    if(!parent || !name || !*name ||
       !strcmp(name, ".") || !strcmp(name, "..")) return -1;
    /* Native EX-word names may be Shift-JIS. A byte 0x5c can be a
       *trailing byte* of a multibyte character, not a separator. */
    for(size_t i=0; name[i]; i++) {
        unsigned char byte=(unsigned char)name[i];
        int lead=(byte>=0x81 && byte<=0x9f) ||
                 (byte>=0xe0 && byte<=0xfc);
        if(lead && name[i+1]) { i++; continue; }
        if(byte=='\\' || byte=='/') return -1;
    }
    size_t n = strlen(parent), m = strlen(name);
    if(n + 1 + m >= EX_PATH_MAX) return -1;
    memcpy(out, parent, n);
    out[n++] = '\\';
    memcpy(out+n, name, m+1);
    return 0;
}

typedef struct {
    const char *directory;
    int first, total;
    ex_entry_t *rows;
    const char *lookfor;
    int found;
    int known_total;
} search_t;

static __attribute__((noinline)) int search_standard(search_t *q)
{
    char pattern[EX_PATH_MAX + 4];
    size_t n = strlen(q->directory);
    if(n + 3 >= sizeof pattern) return -3;
    memcpy(pattern, q->directory, n);
    pattern[n++] = '\\';
    pattern[n++] = '*';
    pattern[n] = '\0';

    char filename[512] = {0};
    unsigned long kind = 0;
    int handle = -1, rc = exword_sys_findfirst(pattern, &handle, filename, &kind);
    if(rc < 0) {
        /* The native enumerator reports end/no matches as -16.
         * Other negative values indicate an inaccessible path/device. */
        return rc == -16 ? 0 : rc;
    }

    int index = 0, scanned = 0;
    do {
        if(++scanned > 65536) { rc=EX_FS_ENUM_STALLED; break; }
        filename[sizeof filename - 1] = '\0';
        const char *name = filename; /* Native EX-word find APIs return a basename. */
        if(*name && strcmp(name, ".") && strcmp(name, "..")) {
            if(q->lookfor && !strcmp(name, q->lookfor)) q->found = 1;
            if(q->rows && index >= q->first && index - q->first < EX_ROWS) {
                ex_entry_t *e = &q->rows[index - q->first];
                size_t length = strlen(name);
                e->truncated = length >= sizeof e->name;
                if(length >= sizeof e->name) length = sizeof e->name-1;
                memcpy(e->name, name, length);
                e->name[length] = '\0';
                e->is_dir = kind == EX_DIRECTORY;
            }
            index++;
        }
        filename[0] = '\0';
        kind = 0;
        if(q->known_total > 0 && q->rows &&
            index >= q->first && index - q->first >= EX_ROWS) { rc = -16; break; }
        rc = exword_sys_findnext(handle, filename, &kind);
    } while(rc >= 0);

    int close_rc = exword_sys_findclose(handle);
    q->total = index;
    /* Some EX-word firmwares signal end-of-enumeration with -1 as well
       as -16. Only a -1 from findfirst() means an empty/unavailable mount;
       after at least one entry, it is normal EOF. */
    if(rc != -16 && rc != -1) return rc;
    if(close_rc < 0) return close_rc;
    return q->known_total > 0 && q->rows ? q->known_total : index;
}

static __attribute__((noinline)) int search_special(search_t *q,
    const volatile uint32_t *table, int sd)
{
    int rc;

    /* FAT compares the eight-character stem and three-character extension
     * independently: '*' alone leaves the extension blank. */
    char pattern[EX_PATH_MAX + 4];
    size_t n = strlen(q->directory);
    if(n + 5 > sizeof pattern) return -3;
    memcpy(pattern, q->directory, n);
    if(!(n == 7 && q->directory[6] == '\\')) pattern[n++] = '\\';
    pattern[n++] = '*';
    if(sd || table) { pattern[n++] = '.'; pattern[n++] = '*'; }
    pattern[n] = '\0';

    char filename[512] = {0};
    /* Only the special backends need this extra scratch buffer. The USB
       LIST window is no longer on the stack. */
    char previous[512];
    previous[0] = 0;
    unsigned long kind = 0, previous_kind = 0;
    int handle = -1;
    rc = find_first(table, pattern, &handle, filename, &kind);
    if(rc != 0) {
        if(rc == -16 || rc == -1) return 0;
        /* A positive native status is not a successful search. */
        return rc < 0 ? rc : -5;
    }
    if(handle < 0) return -5;

    int index = 0, scanned = 0, window_complete = 0;
    for(;;) {
        filename[sizeof filename - 1] = '\0';
        const char *name = filename;
        /* Do not spin forever if an OS backend reports success without
         * advancing. The cap also catches cycles of several entries.
         * This cannot interrupt a syscall which never returns. */
        if(!*name || (scanned && kind == previous_kind &&
           !strcmp(previous,name)) || ++scanned > 65536) {
            rc = EX_FS_ENUM_STALLED;
            break;
        }
        memcpy(previous,name,strlen(name)+1);
        previous_kind = kind;
        if(strcmp(name, ".") && strcmp(name, "..")) {
            if(q->lookfor && !strcmp(name, q->lookfor)) {
                q->found = 1;
                rc = -16;
                break;
            }
            if(q->rows && index >= q->first && index - q->first < EX_ROWS) {
                ex_entry_t *e = &q->rows[index - q->first];
                size_t length = strlen(name);
                e->truncated = length >= sizeof e->name;
                if(length >= sizeof e->name) length = sizeof e->name-1;
                memcpy(e->name, name, length);
                e->name[length] = '\0';
                e->is_dir = kind == EX_DIRECTORY;
            }
            index++;
        }
        if(q->known_total > 0 && q->rows &&
           index >= q->first && index - q->first >= EX_ROWS &&
           index < q->known_total) {
            window_complete = 1;
            rc = -16;
            break;
        }
        filename[0] = '\0';
        kind = 0;
        rc = find_next(table, handle, filename, &kind);
        if(rc != 0) break;
    }

    int close_rc = find_close(table, handle);
    q->total = index;
    if(rc != -16 && rc != -1) return rc < 0 ? rc : -5;
    if(close_rc < 0) return close_rc;
    return window_complete ? q->known_total : index;
}

/* Keep drv0/data0 on the same standard enumeration implementation used
 * by dd15b713. The FAT and ROM-specific changes must not affect NAND.
 * The availability guard is applied before entering either backend. */
static int search_native(search_t *q)
{
    int rc = check_path(q->directory);
    if(rc < 0) return rc;
    int sd = on_volume(q->directory, "crd0") ||
        on_volume(q->directory, "crd1") || on_volume(q->directory, "crd2");
    const volatile uint32_t *table = on_volume(q->directory, "sys0")
        ? verified_file_table() : NULL;
    if(sd || table) return search_special(q, table, sd);
    return search_standard(q);
}

int ex_list(const char *directory, int first, ex_entry_t rows[EX_ROWS])
{
    search_t q = { .directory = directory, .first = first, .rows = rows };
    if(rows) memset(rows, 0, EX_ROWS * sizeof *rows);
    return fs_invoke(GINT_CALL(search_native, (void *)&q));
}

int ex_list_window(const char *directory, int first, int known_total,
    ex_entry_t rows[EX_ROWS])
{
    if(known_total <= 0) return ex_list(directory, first, rows);
    search_t q = { .directory = directory, .first = first,
        .rows = rows, .known_total = known_total };
    memset(rows, 0, EX_ROWS * sizeof *rows);
    return fs_invoke(GINT_CALL(search_native, (void *)&q));
}

int ex_exists_in(const char *directory, const char *name)
{
    search_t q = { .directory = directory, .lookfor = name };
    int rc = fs_invoke(GINT_CALL(search_native, (void *)&q));
    return rc < 0 ? rc : q.found;
}

typedef struct {
    const char *path;
    int offset, limit, size, cache;
    uint8_t *bytes;
} io_t;

static int read_native(io_t *q)
{
    int available = check_path(q->path);
    if(available < 0) return available;
    int fd = open_native(q->path, EX_READ_ONLY, q->cache);
    if(fd < 0) return fd;
    int size = exword_sys_get_filesize(fd);
    if(size < 0) {
        if(q->cache) close_cached();
        else exword_sys_close(fd);
        return size;
    }
    q->size = size;
    int rc = 0;
    if(q->offset < 0) rc = -1;
    else if(q->offset < size && q->limit > 0) {
        rc = exword_sys_seek(fd, q->offset, 0);
        if(rc >= 0) {
            int length = size-q->offset;
            if(length > q->limit) length = q->limit;
            rc = exword_sys_read(fd, q->bytes, length);
            if(rc > length) rc = -1;
        }
    }
    int closed = close_native(fd,q->cache);
    if(rc >= 0 && closed < 0) return closed;
    if(rc < 0 && q->cache) close_cached();
    return rc;
}

int ex_read(const char *path, int offset, uint8_t *data, int max, int *size)
{
    io_t q = { .path = path, .offset = offset, .limit = max,
        .bytes = data, .cache = usb_active };
    if(max < 0 || !size) return -1;
    int rc = fs_invoke(GINT_CALL(read_native, (void *)&q));
    if(rc >= 0) *size = q.size;
    return rc;
}

static int write_native(io_t *q)
{
    int available = check_path(q->path);
    if(available < 0) return available;
    int fd = open_native(q->path, EX_READ_WRITE, q->cache);
    if(fd < 0) return fd;
    int rc = exword_sys_seek(fd, q->offset, 0);
    if(rc >= 0) {
        rc = exword_sys_write(fd, q->bytes, 1);
        if(rc == 1) rc = 0;
        else if(rc >= 0) rc = -1;
    }
    int closed = exword_sys_close(fd);
    return rc >= 0 && closed < 0 ? closed : rc;
}

int ex_write_byte(const char *path, int offset, uint8_t byte)
{
    io_t q = { .path=path, .offset=offset, .bytes=&byte };
    return fs_invoke(GINT_CALL(write_native, (void *)&q));
}

typedef struct {
    const char *a, *b;
    int type;
} op_t;

static int create_native(op_t *q)
{
    int available = check_path(q->a);
    if(available < 0) return available;
    close_cached();
    return exword_sys_create(q->a, q->type);
}
int ex_create(const char *path, int directory)
{
    op_t q = { .a = path, .type = directory ? EX_DIRECTORY : EX_FILE };
    return fs_invoke(GINT_CALL(create_native, (void *)&q));
}
static int delete_native(op_t *q)
{
    int available = check_path(q->a);
    if(available < 0) return available;
    close_cached();
    return exword_sys_delete(q->a);
}
int ex_delete(const char *path)
{
    op_t q = { .a = path };
    return fs_invoke(GINT_CALL(delete_native, (void *)&q));
}
static int rename_native(op_t *q)
{
    int available = check_path(q->a);
    if(available >= 0) available = check_path(q->b);
    if(available < 0) return available;
    close_cached();
    return exword_sys_rename(q->a, q->b);
}
int ex_rename(const char *from, const char *to)
{
    op_t q = { .a = from, .b = to };
    return fs_invoke(GINT_CALL(rename_native, (void *)&q));
}

static int copy_native(op_t *q)
{
    int available = check_path(q->a);
    if(available >= 0) available = check_path(q->b);
    if(available < 0) return available;
    uint8_t buffer[512];
    int source = exword_sys_open(q->a, EX_READ_ONLY);
    if(source < 0) return source;
    int length = exword_sys_get_filesize(source);
    if(length < 0) {
        exword_sys_close(source);
        return length;
    }
    int rc = exword_sys_create(q->b, EX_FILE);
    if(rc < 0) {
        exword_sys_close(source);
        return rc;
    }
    int destination = exword_sys_open(q->b, EX_WRITE_ONLY);
    if(destination < 0) {
        exword_sys_close(source);
        exword_sys_delete(q->b);
        return destination;
    }

    rc = 0;
    int processed = 0;
    while(processed < length) {
        int n = length-processed;
        if(n > (int)sizeof buffer) n = sizeof buffer;
        int count = exword_sys_read(source, buffer, n);
        if(count <= 0 || count > n) { rc = count < 0 ? count : -1; break; }
        int written = 0;
        while(written < count) {
            int w = exword_sys_write(destination, buffer+written, count-written);
            if(w <= 0 || w > count-written) {
                rc = w < 0 ? w : -1;
                break;
            }
            written += w;
        }
        if(rc < 0) break;
        processed += count;
    }

    int close_dest = exword_sys_close(destination);
    int close_source = exword_sys_close(source);
    if(rc >= 0 && close_dest < 0) rc = close_dest;
    if(rc >= 0 && close_source < 0) rc = close_source;
    if(rc < 0) exword_sys_delete(q->b);
    return rc;
}

int ex_copy_file(const char *from, const char *to)
{
    if(!strcmp(from, to)) return -1;
    op_t q = { .a = from, .b = to };
    return fs_invoke(GINT_CALL(copy_native, (void *)&q));
}

typedef struct {
    const char *path;
    int offset, length;
    const uint8_t *bytes;
    int cache;
} write_data_t;

static int remote_write_native(write_data_t *q)
{
    int available = check_path(q->path);
    if(available < 0) return available;
    if(q->offset < 0 || q->length < 0 || q->length > 2048) return -2;
    int fd = exword_sys_open(q->path, EX_READ_WRITE);
    if(fd < 0) return fd;
    int rc = exword_sys_seek(fd, q->offset, 0);
    if(rc >= 0) {
        int n = 0;
        while(n < q->length) {
            int count = exword_sys_write(fd, q->bytes+n, q->length-n);
            if(count <= 0 || count > q->length-n) {
                rc = count < 0 ? count : -1;
                break;
            }
            n += count;
        }
        if(n == q->length) rc = n;
    }
    int closed = close_native(fd,q->cache);
    if(rc < 0 && q->cache) close_cached();
    return rc >= 0 && closed < 0 ? closed : rc;
}
int ex_remote_write(const char *path, int offset,
    const uint8_t *data, int length)
{
    write_data_t q = { .path=path, .offset=offset,
        .length=length, .bytes=data, .cache=usb_active };
    return fs_invoke(GINT_CALL(remote_write_native, (void *)&q));
}

