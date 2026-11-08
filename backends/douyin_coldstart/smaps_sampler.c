/*
 * smaps_sampler: 冷启动内存采样器（设备端，静态链接）
 *
 * 设计：
 *   - 时间线：固定周期读 /proc/<pid>/status（默认 5ms，约 10us/次），
 *     只取 VmRSS/RssAnon/RssFile/RssShmem/SwapPss，不碰 mmap_lock 页表遍历。
 *   - VMA 分解：只在锚点读完整 /proc/<pid>/smaps：
 *       进程出现（spawn）、首帧（host touch anchor 文件）、首帧+1s、首帧+3s。
 *     每次锚点记录单调时钟起止，smaps 与 status 各自落盘。
 *   - 身份：按包名在 /proc 里找 cmdline 完全匹配的主进程，并记录 starttime；
 *     进程换 pid 会写 events.log。
 *
 * 用法：
 *   smaps_sampler --pkg <pkg> --out <dir> --anchor <file> --stop <file>
 *                 [--interval-ms 5] [--duration-s 60] [--tail-ms 1000,3000]
 *
 * 产物（<dir> 下）：
 *   started / ready / done          握手文件
 *   rss_timeline.csv                时间线（mono_ns,uptime_s,pid,vmrss,rssanon,rssfile,rssshmem,swappss）
 *   anchors.tsv                     锚点清单（idx,name,mono_ns,uptime_s,pid,read_ms,smaps_bytes,rss_anon,rss_file）
 *   anchor_<name>_<mono>.smaps      完整 smaps
 *   anchor_<name>_<mono>.status     同一次锚点的 status
 *   meta.txt / events.log
 */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>
#include <dirent.h>
#include <errno.h>
#include <signal.h>
#include <time.h>
#include <sys/stat.h>
#include <stdarg.h>

#define MAX_ANCHORS 8
#define CMDLINE_MAX 256

static volatile sig_atomic_t g_stop;

static void on_signal(int sig) { (void)sig; g_stop = 1; }

static double mono_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static unsigned long long mono_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (unsigned long long)ts.tv_sec * 1000000000ULL + ts.tv_nsec;
}

static double uptime_s(void) {
    char buf[64];
    int fd = open("/proc/uptime", O_RDONLY);
    if (fd < 0) return -1;
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) return -1;
    buf[n] = 0;
    return atof(buf);
}

static void touch(const char *path) {
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd >= 0) close(fd);
}

static int exists(const char *path) {
    return access(path, F_OK) == 0;
}

/* 找 cmdline 与 pkg 完全一致的主进程；返回 pid，找不到 -1 */
static int find_pid(const char *pkg) {
    DIR *d = opendir("/proc");
    if (!d) return -1;
    struct dirent *e;
    int found = -1;
    char path[128], buf[CMDLINE_MAX];
    while ((e = readdir(d))) {
        if (e->d_name[0] < '0' || e->d_name[0] > '9') continue;
        snprintf(path, sizeof(path), "/proc/%.32s/cmdline", e->d_name);
        int fd = open(path, O_RDONLY);
        if (fd < 0) continue;
        ssize_t n = read(fd, buf, sizeof(buf) - 1);
        close(fd);
        if (n <= 0) continue;
        buf[n] = 0;
        if (strcmp(buf, pkg) == 0) { found = atoi(e->d_name); break; }
    }
    closedir(d);
    return found;
}

/* /proc/<pid>/stat 第 22 个字段 starttime（clock ticks since boot） */
static unsigned long long proc_starttime(int pid) {
    char path[64], buf[4096];
    snprintf(path, sizeof(path), "/proc/%d/stat", pid);
    int fd = open(path, O_RDONLY);
    if (fd < 0) return 0;
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) return 0;
    buf[n] = 0;
    char *p = strrchr(buf, ')');
    if (!p) return 0;
    p++;
    int field = 2; /* 从 comm 之后的下一个字段开始计数 */
    char *tok = strtok(p, " ");
    while (tok) {
        field++;
        if (field == 22) return strtoull(tok, NULL, 10);
        tok = strtok(NULL, " ");
    }
    return 0;
}

struct status_mem {
    long vmrss, anon, file, shmem, swap;
};

static int read_status(int pid, struct status_mem *m) {
    char path[64], buf[8192];
    snprintf(path, sizeof(path), "/proc/%d/status", pid);
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) return -1;
    buf[n] = 0;
    m->vmrss = m->anon = m->file = m->shmem = m->swap = -1;
    char *p = buf;
    while (p && *p) {
        if (!strncmp(p, "VmRSS:", 6)) m->vmrss = atol(p + 6);
        else if (!strncmp(p, "RssAnon:", 8)) m->anon = atol(p + 8);
        else if (!strncmp(p, "RssFile:", 8)) m->file = atol(p + 8);
        else if (!strncmp(p, "RssShmem:", 9)) m->shmem = atol(p + 9);
        else if (!strncmp(p, "SwapPss:", 8)) m->swap = atol(p + 8);
        p = strchr(p, '\n');
        if (p) p++;
    }
    return 0;
}

/* 把 /proc/pid/smaps 复制到 dst；返回读到的字节数，失败 -1 */
static long long copy_smaps(int pid, const char *dst) {
    char src[64], buf[65536];
    snprintf(src, sizeof(src), "/proc/%d/smaps", pid);
    int in = open(src, O_RDONLY);
    if (in < 0) return -1;
    int out = open(dst, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (out < 0) { close(in); return -1; }
    long long total = 0;
    ssize_t r;
    while ((r = read(in, buf, sizeof(buf))) > 0) {
        ssize_t off = 0;
        while (off < r) {
            ssize_t w = write(out, buf + off, r - off);
            if (w <= 0) { close(in); close(out); return -1; }
            off += w;
        }
        total += r;
    }
    close(in);
    close(out);
    return r < 0 ? -1 : total;
}

struct anchor_slot {
    char name[32];
    double due;      /* mono 时间；0 = 未安排 */
    int done;
};

static FILE *g_anchors_tsv;
static char g_outdir[256];

static void dump_anchor(int pid, const char *name, int idx) {
    unsigned long long t0 = mono_ns();
    double up0 = uptime_s();
    char smaps_path[512], status_path[512];
    snprintf(smaps_path, sizeof(smaps_path), "%s/anchor_%s_%llu.smaps", g_outdir, name, t0);
    snprintf(status_path, sizeof(status_path), "%s/anchor_%s_%llu.status", g_outdir, name, t0);
    long long bytes = copy_smaps(pid, smaps_path);
    unsigned long long t1 = mono_ns();
    struct status_mem m = {0};
    read_status(pid, &m);
    /* status 也各存一份（读取时刻在 smaps 之后，单独带时间戳） */
    {
        char sp[64], buf[8192];
        snprintf(sp, sizeof(sp), "/proc/%d/status", pid);
        int in = open(sp, O_RDONLY);
        if (in >= 0) {
            ssize_t n = read(in, buf, sizeof(buf) - 1);
            close(in);
            if (n > 0) {
                int of = open(status_path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
                if (of >= 0) { (void)!write(of, buf, n); close(of); }
            }
        }
    }
    if (g_anchors_tsv) {
        fprintf(g_anchors_tsv,
                "%d\t%s\t%llu\t%.3f\t%d\t%.2f\t%lld\t%ld\t%ld\n",
                idx, name, t0, up0, pid, (t1 - t0) / 1e6, bytes, m.anon, m.file);
        fflush(g_anchors_tsv);
    }
    fprintf(stderr, "anchor %s: read_ms=%.2f bytes=%lld anon=%ld file=%ld\n",
            name, (t1 - t0) / 1e6, bytes, m.anon, m.file);
}

static void log_event(const char *dir, const char *fmt, ...) {
    char path[512];
    snprintf(path, sizeof(path), "%s/events.log", dir);
    FILE *f = fopen(path, "a");
    if (!f) return;
    va_list ap;
    va_start(ap, fmt);
    vfprintf(f, fmt, ap);
    va_end(ap);
    fputc('\n', f);
    fclose(f);
}

static void usage(const char *prog) {
    fprintf(stderr,
            "usage: %s --pkg PKG --out DIR --anchor FILE --stop FILE "
            "[--interval-ms 5] [--duration-s 60] [--tail-ms 1000,3000] [--no-spawn-anchor]\n",
            prog);
}

int main(int argc, char **argv) {
    const char *pkg = NULL, *out = NULL, *anchor = NULL, *stop = NULL;
    int interval_ms = 5;
    double duration_s = 60.0;
    int spawn_anchor = 1;
    double tails_ms[MAX_ANCHORS];
    int n_tails = 0, i;

    for (i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--pkg") && i + 1 < argc) pkg = argv[++i];
        else if (!strcmp(argv[i], "--out") && i + 1 < argc) out = argv[++i];
        else if (!strcmp(argv[i], "--anchor") && i + 1 < argc) anchor = argv[++i];
        else if (!strcmp(argv[i], "--stop") && i + 1 < argc) stop = argv[++i];
        else if (!strcmp(argv[i], "--interval-ms") && i + 1 < argc) interval_ms = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--duration-s") && i + 1 < argc) duration_s = atof(argv[++i]);
        else if (!strcmp(argv[i], "--tail-ms") && i + 1 < argc) {
            char *s = argv[++i];
            char *tok = strtok(s, ",");
            while (tok && n_tails < MAX_ANCHORS) {
                tails_ms[n_tails++] = atof(tok);
                tok = strtok(NULL, ",");
            }
        } else if (!strcmp(argv[i], "--no-spawn-anchor")) spawn_anchor = 0;
        else { usage(argv[0]); return 2; }
    }
    if (!pkg || !out || !anchor || !stop) { usage(argv[0]); return 2; }
    if (interval_ms < 1) interval_ms = 1;
    snprintf(g_outdir, sizeof(g_outdir), "%s", out);

    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);

    mkdir(out, 0755);
    char path[512];
    snprintf(path, sizeof(path), "%s/started", out);
    touch(path);

    int pid = -1;
    unsigned long long starttime = 0;
    double t_begin = mono_s();
    double next_sample = t_begin;
    double t_firstframe = 0;

    struct anchor_slot tail[MAX_ANCHORS];
    memset(tail, 0, sizeof(tail));
    for (i = 0; i < n_tails; i++) {
        snprintf(tail[i].name, sizeof(tail[i].name), "tail%.0fms", tails_ms[i]);
        tail[i].due = 0;
        tail[i].done = 0;
    }

    snprintf(path, sizeof(path), "%s/anchors.tsv", out);
    g_anchors_tsv = fopen(path, "w");
    if (g_anchors_tsv)
        fprintf(g_anchors_tsv, "idx\tname\tmono_ns\tuptime_s\tpid\tread_ms\tsmaps_bytes\trss_anon_kb\trss_file_kb\n");

    snprintf(path, sizeof(path), "%s/rss_timeline.csv", out);
    FILE *csv = fopen(path, "w");
    if (!csv) { perror("rss_timeline.csv"); return 1; }
    fprintf(csv, "mono_ns,uptime_s,pid,vmrss_kb,rssanon_kb,rssfile_kb,rssshmem_kb,swappss_kb\n");
    fflush(csv);

    snprintf(path, sizeof(path), "%s/meta.txt", out);
    FILE *meta = fopen(path, "w");
    if (meta) {
        fprintf(meta, "pkg=%s interval_ms=%d duration_s=%.1f\n", pkg, interval_ms, duration_s);
        fclose(meta);
    }

    int anchor_taken = 0, idx = 0;
    while (!g_stop && (mono_s() - t_begin) < duration_s) {
        double now = mono_s();

        /* 找进程 / 换 pid 检测 */
        if (pid < 0) {
            int p = find_pid(pkg);
            if (p > 0) {
                pid = p;
                starttime = proc_starttime(pid);
                snprintf(path, sizeof(path), "%s/ready", out);
                touch(path);
                snprintf(path, sizeof(path), "%s/meta.txt", out);
                meta = fopen(path, "a");
                if (meta) {
                    fprintf(meta, "pid=%d starttime_ticks=%llu\n", pid, starttime);
                    fclose(meta);
                }
                log_event(out, "pid_found pid=%d starttime=%llu", pid, starttime);
                if (spawn_anchor) dump_anchor(pid, "spawn", idx++);
                next_sample = now;
            } else {
                usleep(20000);
                continue;
            }
        } else {
            unsigned long long st = proc_starttime(pid);
            if (st == 0) {
                log_event(out, "pid_lost pid=%d at %.3f", pid, now);
                pid = -1;
                continue;
            }
            if (starttime && st != starttime) {
                log_event(out, "pid_reused? pid=%d starttime %llu -> %llu",
                          pid, starttime, st);
                starttime = st;
            }
        }

        /* 锚点：host 在解析到首帧后 touch anchor 文件 */
        if (!anchor_taken && exists(anchor)) {
            anchor_taken = 1;
            t_firstframe = now;
            dump_anchor(pid, "firstframe", idx++);
            for (i = 0; i < n_tails; i++)
                tail[i].due = t_firstframe + tails_ms[i] / 1000.0;
            log_event(out, "firstframe_anchor at %.3f", now);
        }
        for (i = 0; i < n_tails; i++) {
            if (tail[i].due > 0 && !tail[i].done && now >= tail[i].due) {
                dump_anchor(pid, tail[i].name, idx++);
                tail[i].done = 1;
            }
        }

        /* 固定排程的状态采样 */
        if (now >= next_sample) {
            struct status_mem m;
            if (read_status(pid, &m) == 0) {
                fprintf(csv, "%llu,%.3f,%d,%ld,%ld,%ld,%ld,%ld\n",
                        mono_ns(), uptime_s(), pid,
                        m.vmrss, m.anon, m.file, m.shmem, m.swap);
                fflush(csv);
            } else {
                log_event(out, "status_read_fail pid=%d", pid);
            }
            next_sample += interval_ms / 1000.0;
            if (now - next_sample > 1.0) next_sample = now + interval_ms / 1000.0;
        }

        if (exists(stop)) break;

        /* 精确睡到下一个采样点（最多 5ms，便于及时响应锚点/停止） */
        double sleep_s = next_sample - mono_s();
        if (sleep_s > 0.005) sleep_s = 0.005;
        if (sleep_s > 0) usleep((useconds_t)(sleep_s * 1e6));
    }

    /* 停止时若还没抓到首帧锚点，补一个，避免完全没有 VMA 数据 */
    if (pid > 0 && !anchor_taken) dump_anchor(pid, "final", idx++);

    if (g_anchors_tsv) fclose(g_anchors_tsv);
    fclose(csv);
    snprintf(path, sizeof(path), "%s/done", out);
    touch(path);
    log_event(out, "exit pid=%d anchors=%d", pid, idx);
    return 0;
}
