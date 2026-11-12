#define _GNU_SOURCE
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define DEFAULT_SIZE_MB (100UL)
#define DEFAULT_SEED 88172645463325252ULL

enum pattern {
	PAT_LEGACY,
	PAT_PERIOD2K,
	PAT_COUNTER4K,
};

static uint64_t rand_state = DEFAULT_SEED;

static const char *pattern_label(enum pattern p)
{
	switch (p) {
	case PAT_PERIOD2K:
		return "period2k";
	case PAT_COUNTER4K:
		return "counter4k";
	case PAT_LEGACY:
	default:
		return "legacy";
	}
}

static int parse_pattern(const char *s, enum pattern *out)
{
	if (!strcmp(s, "legacy")) {
		*out = PAT_LEGACY;
	} else if (!strcmp(s, "period2k")) {
		*out = PAT_PERIOD2K;
	} else if (!strcmp(s, "counter4k")) {
		*out = PAT_COUNTER4K;
	} else {
		fprintf(stderr, "unknown pattern %s "
			"(legacy|period2k|counter4k)\n", s);
		return -1;
	}
	return 0;
}

static uint64_t xorshift64(void)
{
	uint64_t s = rand_state;

	s ^= s << 13;
	s ^= s >> 7;
	s ^= s << 17;
	rand_state = s;
	return s;
}

static double elapsed_sec(const struct timespec *start,
                          const struct timespec *end)
{
	return (end->tv_sec - start->tv_sec) +
	       (end->tv_nsec - start->tv_nsec) / 1e9;
}

static uint64_t ts_ns(const struct timespec *t)
{
	return (uint64_t)t->tv_sec * 1000000000ULL + (uint64_t)t->tv_nsec;
}

/* /proc/self/stat 第 10/12 字段 = minor/major page faults */
static void get_faults(unsigned long *minflt, unsigned long *majflt)
{
	FILE *f = fopen("/proc/self/stat", "r");
	unsigned long mn = 0, mj = 0;
	int i;

	if (f) {
		for (i = 0; i < 9; i++)
			fscanf(f, "%*s");
		fscanf(f, "%lu %*s %lu", &mn, &mj);
		fclose(f);
	}
	*minflt = mn;
	*majflt = mj;
}

/* /proc/self/smaps_rollup 的 Rss/Swap（kB）；读不到返回 -1。 */
static int read_smaps_rollup(unsigned long *rss_kb, unsigned long *swap_kb)
{
	FILE *f = fopen("/proc/self/smaps_rollup", "r");
	char line[256];
	int got = 0;

	if (!f)
		return -1;
	*rss_kb = 0;
	*swap_kb = 0;
	while (fgets(line, sizeof(line), f)) {
		if (!strncmp(line, "Rss:", 4)) {
			*rss_kb = strtoul(line + 4, NULL, 10);
			got++;
		} else if (!strncmp(line, "Swap:", 5)) {
			*swap_kb = strtoul(line + 5, NULL, 10);
			got++;
		}
	}
	fclose(f);
	return got == 2 ? 0 : -1;
}

/* 逐 4K 读首 8 字节把页从 zram 换回（16K folio 下一次 fault 会批量映射
 * 多个 PTE，实际 fault 数看 majflt）。checksum 供跨轮数据完整性校验。 */
static double swapin_touch(void *p, size_t bytes, unsigned long long *checksum)
{
	unsigned char *base = p;
	unsigned long long sum = 0;
	struct timespec t0, t1;
	size_t off;

	clock_gettime(CLOCK_MONOTONIC, &t0);
	for (off = 0; off < bytes; off += 4096)
		sum += *(volatile unsigned long *)(base + off);
	clock_gettime(CLOCK_MONOTONIC, &t1);
	*checksum = sum;
	return elapsed_sec(&t0, &t1);
}

static int read_line(const char *path, char *buf, size_t len)
{
	FILE *f = fopen(path, "r");

	if (!f)
		return -1;
	if (!fgets(buf, len, f)) {
		fclose(f);
		return -1;
	}
	fclose(f);
	buf[strcspn(buf, "\n")] = '\0';
	return 0;
}

/* 读 "always inherit madvise [never]" 这类带 [] 的当前值；没有 [] 就返回整行。 */
static void read_current_token(const char *path, char *out, size_t len)
{
	char line[256];
	char *p, *e;

	if (read_line(path, line, sizeof(line))) {
		snprintf(out, len, "?");
		return;
	}
	p = strchr(line, '[');
	if (p) {
		e = strchr(p + 1, ']');
		if (e) {
			*e = '\0';
			snprintf(out, len, "%s", p + 1);
			return;
		}
	}
	snprintf(out, len, "%s", line);
}

/* 从文件逐页读入匿名内存（与工友 mthp_pageout_bench 一致，保证 anon 页） */
static int fill_from_file(void *p, size_t bytes, const char *path)
{
	unsigned char *base = p;
	unsigned long npages = bytes / 4096;
	unsigned long i;
	int fd;

	fd = open(path, O_RDONLY | O_CLOEXEC);
	if (fd < 0) {
		perror("open corpus");
		return -1;
	}
	for (i = 0; i < npages; i++) {
		size_t done = 0;

		while (done < 4096) {
			ssize_t r = pread(fd, base + i * 4096 + done,
					  4096 - done, (off_t)i * 4096 + done);
			if (r < 0) {
				perror("pread");
				close(fd);
				return -1;
			}
			if (r == 0)
				break;
			done += r;
		}
	}
	close(fd);
	return 0;
}

static void fill_synthetic(void *p, size_t bytes, enum pattern pattern,
			   uint64_t seed)
{
	size_t i;

	switch (pattern) {
	case PAT_PERIOD2K: {
		uint64_t block[256];	/* 2KB */
		size_t off;

		rand_state = seed;
		for (i = 0; i < sizeof(block) / sizeof(block[0]); i++)
			block[i] = xorshift64();
		for (off = 0; off < bytes; off += sizeof(block)) {
			size_t n = bytes - off;

			if (n > sizeof(block))
				n = sizeof(block);
			memcpy((char *)p + off, block, n);
		}
		break;
	}
	case PAT_COUNTER4K: {
		size_t off;

		for (off = 0; off < bytes; off += 4096) {
			size_t n = bytes - off;
			int v = (int)(off / 4096) + 1;

			if (n > 4096)
				n = 4096;
			if (n >= sizeof(v)) {
				memcpy((char *)p + off, &v, sizeof(v));
				memset((char *)p + off + sizeof(v), 0,
				       n - sizeof(v));
			} else {
				memset((char *)p + off, 0, n);
			}
		}
		break;
	}
	case PAT_LEGACY:
	default:
		/* 原始 bench 默认 pattern：incrementing 32-bit words */
		for (i = 0; i < bytes / sizeof(unsigned long); i++)
			((unsigned long *)p)[i] = i & 0xfff;
		break;
	}
}

struct zram_mm_stat {
	uint64_t orig, compr, mem_used, mem_limit, mem_used_max;
	uint64_t same_pages, pages_compacted, huge_pages, huge_pages_since;
};

#define MP_STAT_PATH "/sys/block/zram0/multi_pages_stat"

struct zram_mp_stat {
	uint64_t multi_read, multi_write;
	uint64_t multi_read_partial, multi_write_partial;
	uint64_t multi_failed_reads, multi_failed_writes;
};

static int read_mp_stat(struct zram_mp_stat *st)
{
	FILE *f = fopen(MP_STAT_PATH, "r");
	char key[64];
	unsigned long long val;

	if (!f)
		return -1;
	memset(st, 0, sizeof(*st));
	while (fscanf(f, "%63s %llu", key, &val) == 2) {
		if (!strcmp(key, "multi_read"))
			st->multi_read = val;
		else if (!strcmp(key, "multi_write"))
			st->multi_write = val;
		else if (!strcmp(key, "multi_read_partial"))
			st->multi_read_partial = val;
		else if (!strcmp(key, "multi_write_partial"))
			st->multi_write_partial = val;
		else if (!strcmp(key, "multi_failed_reads"))
			st->multi_failed_reads = val;
		else if (!strcmp(key, "multi_failed_writes"))
			st->multi_failed_writes = val;
	}
	fclose(f);
	return 0;
}

#define ZS_CLASS_PATH "/sys/kernel/debug/zsmalloc/zram0/classes"

struct zs_class_totals {
	unsigned long long class_capacity;
	unsigned long long mem_used;
	unsigned long long mem_raw;	/* pages_used 原值，不做 order2 放大 */
	unsigned long long objects;
	unsigned long long base_pages;
	unsigned int classes;
};

static int read_zs_class_totals(struct zs_class_totals *t)
{
	FILE *f = fopen(ZS_CLASS_PATH, "r");
	char line[4096];

	if (!f)
		return -1;
	memset(t, 0, sizeof(*t));
	while (fgets(line, sizeof(line), f)) {
		char *tok[64];
		char *p;
		int n = 0;
		unsigned long size;
		unsigned long long obj_used, pages_used, base_pages;

		p = strtok(line, " \t\n");
		while (p && n < (int)(sizeof(tok) / sizeof(tok[0]))) {
			tok[n++] = p;
			p = strtok(NULL, " \t\n");
		}
		if (n < 6 || !strcmp(tok[0], "class") || !strcmp(tok[0], "Total"))
			continue;
		size = strtoul(tok[1], NULL, 10);
		if (!size)
			continue;
		obj_used = strtoull(tok[n - 4], NULL, 10);
		pages_used = strtoull(tok[n - 3], NULL, 10);
		/* 当前实验固定 order-2（16K）多页对象；>4K 的 class 每个
		 * pages_used 是一个 order-2 zspage，换算成 4 个 base page。 */
		base_pages = pages_used * (size > 4096 ? 4 : 1);
		t->class_capacity += obj_used * size;
		t->mem_used += base_pages * 4096;
		t->mem_raw += pages_used * 4096;
		t->objects += obj_used;
		t->base_pages += base_pages;
		t->classes++;
	}
	fclose(f);
	return 0;
}

static int read_mm_stat(struct zram_mm_stat *st)
{
	FILE *f = fopen("/sys/block/zram0/mm_stat", "r");
	int n;

	if (!f)
		return -1;
	n = fscanf(f, "%llu %llu %llu %llu %llu %llu %llu %llu %llu",
		   (unsigned long long *)&st->orig,
		   (unsigned long long *)&st->compr,
		   (unsigned long long *)&st->mem_used,
		   (unsigned long long *)&st->mem_limit,
		   (unsigned long long *)&st->mem_used_max,
		   (unsigned long long *)&st->same_pages,
		   (unsigned long long *)&st->pages_compacted,
		   (unsigned long long *)&st->huge_pages,
		   (unsigned long long *)&st->huge_pages_since);
	fclose(f);
	return n == 9 ? 0 : -1;
}

int main(int argc, char **argv)
{
	unsigned long *p;
	size_t size;
	size_t size_mb = DEFAULT_SIZE_MB;
	const char *file = NULL;
	int rounds = 1;
	int fault_probe = 0;
	int swapin = 0;
	int have_mp = 0;
	enum pattern pattern = PAT_LEGACY;
	uint64_t seed = DEFAULT_SEED;
	char zram_alg[64], zram_bypass[64], thp16k[64];
	struct timespec start, end;
	struct zram_mm_stat mm_before, mm_after;
	struct zram_mp_stat mp_before, mp_after;
	double fill_sum = 0, pageout_sum = 0;
	unsigned long orig_sum = 0, compr_sum = 0, huge_sum = 0, same_sum = 0;
	unsigned long mp_write_sum = 0, mp_write_partial_sum = 0;
	unsigned long mp_fail_write_sum = 0;
	double swapin_sum = 0;
	unsigned long long first_chk = 0;
	int chk_bad = 0;
	int r;

	for (int i = 1; i < argc; i++) {
		if (!strcmp(argv[i], "--fault-probe"))
			fault_probe = 1;
		else if (!strcmp(argv[i], "--swapin"))
			swapin = 1;
		else if (!strcmp(argv[i], "--file") && i + 1 < argc)
			file = argv[++i];
		else if (!strcmp(argv[i], "--rounds") && i + 1 < argc)
			rounds = atoi(argv[++i]);
		else if (!strcmp(argv[i], "--size-mb") && i + 1 < argc)
			size_mb = strtoul(argv[++i], NULL, 0);
		else if (!strcmp(argv[i], "--pattern") && i + 1 < argc) {
			if (parse_pattern(argv[++i], &pattern))
				return 1;
		} else if (!strcmp(argv[i], "--seed") && i + 1 < argc)
			seed = strtoull(argv[++i], NULL, 0);
		else {
			fprintf(stderr, "unknown arg %s\n", argv[i]);
			return 1;
		}
	}
	if (rounds < 1)
		rounds = 1;

	if (file) {
		struct stat st;

		if (stat(file, &st) != 0 || st.st_size <= 0) {
			perror("stat corpus");
			return 1;
		}
		/* mmap 整个文件（页对齐），与工友 mb=0 全量测法一致 */
		size = (size_t)((st.st_size / 4096) * 4096);
	} else {
		if (size_mb < 1 || size_mb > 8192) {
			fprintf(stderr, "bad --size-mb %zu\n", size_mb);
			return 1;
		}
		size = size_mb * 1024 * 1024;
	}

	p = mmap(NULL, size, PROT_READ | PROT_WRITE,
		 MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (p == MAP_FAILED) {
		perror("mmap");
		return 1;
	}

	read_current_token("/sys/block/zram0/comp_algorithm",
			   zram_alg, sizeof(zram_alg));
	read_line("/proc/sys/vm/zram_multi_pages_bypass",
		  zram_bypass, sizeof(zram_bypass));
	read_current_token(
		"/sys/kernel/mm/transparent_hugepage/hugepages-16kB/enabled",
		thp16k, sizeof(thp16k));

	printf("size:    %zu bytes rounds=%d pattern=%s size_mb=%zu seed=0x%llx swapin=%d\n",
	       size, rounds, file ? "corpus" : pattern_label(pattern),
	       size >> 20, (unsigned long long)seed, swapin);
	{
		struct zram_mp_stat probe;

		have_mp = (read_mp_stat(&probe) == 0);
	}
	printf("env:     zram_alg=[%s] bypass=%s thp16k=[%s] mp_stat=%d\n",
	       zram_alg, zram_bypass[0] ? zram_bypass : "?", thp16k,
	       have_mp);
	fflush(stdout);

	/* --fault-probe：拆分 fault 时间与写内存时间（直接测量 + minflt 佐证）
	 *   T_fault ：每 4KB 写首 8 字节（触发全部 fault，不写满；16K mTHP 下
	 *             每 folio 首个 4KB 的 touch 触发一次 fault，fault 数=folio 数）
	 *   T_write ：同一区域完整写（页已建立，零 fault）
	 * 闭合验证：T_fault + T_write 应与正常模式单轮 T_total 吻合（≤5%）。 */
	if (fault_probe) {
		struct timespec t1, t2, t3, t4;
		unsigned long fa0, fa1, fb0, fb1, fmj;
		double tf, tw;

		get_faults(&fa0, &fmj);
		clock_gettime(CLOCK_MONOTONIC, &t1);
		for (unsigned long off = 0; off < size; off += 4096)
			*(volatile unsigned long *)((char *)p + off) = 0xdeadbeefUL;
		clock_gettime(CLOCK_MONOTONIC, &t2);
		get_faults(&fa1, &fmj);

		get_faults(&fb0, &fmj);
		clock_gettime(CLOCK_MONOTONIC, &t3);
		if (file)
			fill_from_file(p, size, file);
		else
			fill_synthetic(p, size, pattern, seed);
		clock_gettime(CLOCK_MONOTONIC, &t4);
		get_faults(&fb1, &fmj);

		tf = elapsed_sec(&t1, &t2);
		tw = elapsed_sec(&t3, &t4);
		printf("fault_probe T_fault=%.6f T_write=%.6f sum=%.6f "
		       "faults_touch=%lu faults_write=%lu\n",
		       tf, tw, tf + tw, fa1 - fa0, fb1 - fb0);
		munmap(p, size);
		return 0;
	}

	for (r = 0; r < rounds; r++) {
		double fill_time, pageout_time;
		struct zs_class_totals zs_before = {0}, zs_after = {0};
		int zs_ok = 0;
		double swapin_time = -1.0;
		long sw_minflt = -1, sw_majflt = -1;
		long rss_b = -1, swap_b = -1, rss_a = -1, swap_a = -1;
		long mpr_d = -1, mprp_d = -1, mpfr_d = -1;
		long long sw_zram_mem = -1, sw_zs_obj = -1;
		unsigned long long sw_chk = ~0ULL;

		if (r > 0) {
			/* 清理上一轮：丢弃本进程页（含 swap cache → zram 释放），
			 * 不动 zram 设备本身（与工友 MADV_DONTNEED 同款） */
			if (madvise(p, size, MADV_DONTNEED)) {
				perror("madvise(MADV_DONTNEED)");
				munmap(p, size);
				return 1;
			}
		}

		/* Fill（corpus = pread IO，单独计时；合成 = 内存写循环） */
		clock_gettime(CLOCK_MONOTONIC, &start);
		if (file) {
			if (fill_from_file(p, size, file)) {
				munmap(p, size);
				return 1;
			}
		} else {
			fill_synthetic(p, size, pattern, seed);
		}
		clock_gettime(CLOCK_MONOTONIC, &end);
		fill_time = elapsed_sec(&start, &end);

		if (read_mm_stat(&mm_before)) {
			printf("round %d FAIL mm_stat before\n", r);
			munmap(p, size);
			return 1;
		}
		if (!have_mp || read_mp_stat(&mp_before))
			memset(&mp_before, 0, sizeof(mp_before));
		zs_ok = (read_zs_class_totals(&zs_before) == 0);

		clock_gettime(CLOCK_MONOTONIC, &start);
		if (madvise(p, size, MADV_PAGEOUT)) {
			perror("madvise(MADV_PAGEOUT)");
			munmap(p, size);
			return 1;
		}
		clock_gettime(CLOCK_MONOTONIC, &end);
		pageout_time = elapsed_sec(&start, &end);
		uint64_t po_start_ns = ts_ns(&start);
		uint64_t po_end_ns = ts_ns(&end);

		if (read_mm_stat(&mm_after)) {
			printf("round %d FAIL mm_stat after\n", r);
			munmap(p, size);
			return 1;
		}
		if (zs_ok)
			zs_ok = (read_zs_class_totals(&zs_after) == 0);
		if (!have_mp || read_mp_stat(&mp_after))
			memset(&mp_after, 0, sizeof(mp_after));

		/* --swapin：在 MADV_DONTNEED 之前把页从 zram 换回。
		 * DONTNEED 会 zap swap entry 并释放 swap slot（zram 对象），
		 * 之后就只能拿到零页，所以换入必须插在 pageout 与清理之间。 */
		if (swapin) {
			struct zram_mm_stat mm_sw;
			struct zram_mp_stat mp_sw;
			struct zs_class_totals zs_sw = {0};
			unsigned long mf0, mj0, mf1, mj1, r0, s0;

			if (!read_smaps_rollup(&r0, &s0)) {
				rss_b = (long)r0;
				swap_b = (long)s0;
			}
			get_faults(&mf0, &mj0);
			swapin_time = swapin_touch(p, size, &sw_chk);
			get_faults(&mf1, &mj1);
			sw_minflt = (long)(mf1 - mf0);
			sw_majflt = (long)(mj1 - mj0);
			if (!read_smaps_rollup(&r0, &s0)) {
				rss_a = (long)r0;
				swap_a = (long)s0;
			}

			if (!read_mm_stat(&mm_sw))
				sw_zram_mem = (long long)mm_sw.mem_used;
			if (!read_mp_stat(&mp_sw)) {
				mpr_d = (long)(mp_sw.multi_read -
					       mp_after.multi_read);
				mprp_d = (long)(mp_sw.multi_read_partial -
						mp_after.multi_read_partial);
				mpfr_d = (long)(mp_sw.multi_failed_reads -
						mp_after.multi_failed_reads);
			}
			if (!read_zs_class_totals(&zs_sw))
				sw_zs_obj = (long long)zs_sw.objects;

			swapin_sum += swapin_time;
			if (r == 0)
				first_chk = sw_chk;
			else if (sw_chk != first_chk)
				chk_bad++;

			if (swap_b >= 0 && swap_b < (long)((size >> 10) * 95 / 100))
				printf("WARN: round %d swap_before_kb=%ld < 95%% "
				       "of %zu KB; MADV_PAGEOUT did not swap out "
				       "all pages\n", r, swap_b, size >> 10);
			if (swap_a > (long)((size >> 10) / 100))
				printf("WARN: round %d swap_after_kb=%ld; swap "
				       "entries left after swapin\n", r, swap_a);
		}

		{
			unsigned long orig_d = (unsigned long)(mm_after.orig - mm_before.orig);
			unsigned long compr_d = (unsigned long)(mm_after.compr - mm_before.compr);
			unsigned long huge_d = (unsigned long)(mm_after.huge_pages_since - mm_before.huge_pages_since);
			unsigned long same_d = (unsigned long)(mm_after.same_pages - mm_before.same_pages);
			unsigned long mpw_d = (unsigned long)(mp_after.multi_write - mp_before.multi_write);
			unsigned long mpwp_d = (unsigned long)(mp_after.multi_write_partial - mp_before.multi_write_partial);
			unsigned long mpfw_d = (unsigned long)(mp_after.multi_failed_writes - mp_before.multi_failed_writes);
			long long mm_mem_d = (long long)mm_after.mem_used -
					     (long long)mm_before.mem_used;
			long long zs_cap_d = -1, zs_mem_d = -1, zs_obj_d = -1;
			long long zs_frag_d = -1, zs_round_d = -1, zs_raw_d = -1;

			if (zs_ok) {
				zs_cap_d = (long long)zs_after.class_capacity -
					   (long long)zs_before.class_capacity;
				zs_mem_d = (long long)zs_after.mem_used -
					   (long long)zs_before.mem_used;
				zs_raw_d = (long long)zs_after.mem_raw -
					   (long long)zs_before.mem_raw;
				zs_obj_d = (long long)zs_after.objects -
					   (long long)zs_before.objects;
				zs_frag_d = zs_mem_d - zs_cap_d;
				zs_round_d = zs_cap_d - (long long)compr_d;
			}

			fill_sum += fill_time;
			pageout_sum += pageout_time;
			orig_sum += orig_d;
			compr_sum += compr_d;
			huge_sum += huge_d;
			same_sum += same_d;
			mp_write_sum += mpw_d;
			mp_write_partial_sum += mpwp_d;
			mp_fail_write_sum += mpfw_d;

			printf("round %d fill=%.6f pageout=%.6f orig_delta=%lu compr_delta=%lu huge_delta=%lu same_delta=%lu mp_write_delta=%lu mp_write_partial_delta=%lu mp_failed_writes_delta=%lu mm_mem_delta=%lld zs_class_cap_delta=%lld zs_mem_delta=%lld zs_mem_raw_delta=%lld zs_internal_frag_delta=%lld zs_class_rounding_delta=%lld zs_obj_delta=%lld po_start_ns=%llu po_end_ns=%llu swapin=%.6f swapin_minflt=%ld swapin_majflt=%ld swap_before_kb=%ld swap_after_kb=%ld rss_before_kb=%ld rss_after_kb=%ld mp_read_delta=%ld mp_read_partial_delta=%ld mp_failed_reads_delta=%ld swapin_zram_mem=%lld swapin_zs_obj=%lld swapin_chk=0x%llx\n",
			       r, fill_time, pageout_time, orig_d, compr_d, huge_d,
			       same_d, mpw_d, mpwp_d, mpfw_d,
			       mm_mem_d,
			       zs_cap_d, zs_mem_d, zs_raw_d, zs_frag_d, zs_round_d,
			       zs_obj_d,
			       (unsigned long long)po_start_ns,
			       (unsigned long long)po_end_ns,
			       swapin_time, sw_minflt, sw_majflt,
			       swap_b, swap_a, rss_b, rss_a,
			       mpr_d, mprp_d, mpfr_d,
			       sw_zram_mem, sw_zs_obj, sw_chk);
			fflush(stdout);
		}
	}

	printf("avg fill=%.6f pageout=%.6f swapin=%.6f (n=%d) compr_ratio=%.4f orig_avg=%lu compr_avg=%lu huge_avg=%.1f same_avg=%.1f mp_write_avg=%.1f mp_write_partial_avg=%.1f mp_failed_writes_avg=%.1f\n",
	       fill_sum / rounds, pageout_sum / rounds,
	       swapin ? swapin_sum / rounds : -1.0, rounds,
	       compr_sum ? (double)compr_sum / orig_sum : 0.0,
	       orig_sum / rounds, compr_sum / rounds,
	       (double)huge_sum / rounds, (double)same_sum / rounds,
	       (double)mp_write_sum / rounds,
	       (double)mp_write_partial_sum / rounds,
	       (double)mp_fail_write_sum / rounds);
	if (!file && same_sum > 0) {
		printf("WARN: pattern=%s hit zram same-filled fast path "
		       "(same_delta=%lu pages); compression algorithm was bypassed\n",
		       pattern_label(pattern), same_sum);
	}
	if (swapin && chk_bad)
		printf("WARN: swapin checksum mismatch in %d round(s); "
		       "swapped-in data differs from round 0\n", chk_bad);
	fflush(stdout);

	munmap(p, size);
	return 0;
}
