#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sched.h>
#include <time.h>
#include <unistd.h>

#define PAGE 4096UL

static uint64_t ns_now(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000000000ULL + ts.tv_nsec;
}

static void faults(long *minflt, long *majflt)
{
	FILE *f = fopen("/proc/self/stat", "r");
	char buf[4096];
	if (!f)
		return;
	if (fgets(buf, sizeof(buf), f)) {
		char *p = strrchr(buf, ')');
		long min = 0, maj = 0;
		if (p) {
			/* fields after comm: state, ppid, ...; minflt is field 10,
			 * majflt 12.  parse a few ints and pick by position.
			 */
			int idx = 0;
			char *tok = strtok(p + 2, " ");
			while (tok) {
				idx++;
				if (idx == 8) min = atol(tok);
				if (idx == 10) maj = atol(tok);
				tok = strtok(NULL, " ");
			}
		}
		*minflt = min;
		*majflt = maj;
	}
	fclose(f);
}

static int anon_test(size_t mb, int iters)
{
	size_t len = mb << 20;
	unsigned char *p = mmap(NULL, len, PROT_READ | PROT_WRITE,
				MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (p == MAP_FAILED) {
		perror("mmap anon");
		return 1;
	}
	madvise(p, len, MADV_HUGEPAGE);

	for (int it = 0; it < iters; it++) {
		long m0, M0, m1, M1;
		faults(&m0, &M0);
		uint64_t t0 = ns_now();
		for (size_t i = 0; i < len; i += PAGE)
			p[i] = (unsigned char)(i + it);
		uint64_t t1 = ns_now();
		faults(&m1, &M1);
		printf("anon fault iter=%d ms=%.3f minflt=%ld majflt=%ld\n",
		       it, (t1 - t0) / 1e6, m1 - m0, M1 - M0);

		/* Force pages out, then fault them back in. */
		madvise(p, len, MADV_PAGEOUT);
		usleep(100000);
		faults(&m0, &M0);
		t0 = ns_now();
		volatile uint64_t sum = 0;
		for (size_t i = 0; i < len; i += PAGE)
			sum += p[i];
		t1 = ns_now();
		faults(&m1, &M1);
		printf("anon swapin iter=%d ms=%.3f minflt=%ld majflt=%ld sum=%" PRIu64 "\n",
		       it, (t1 - t0) / 1e6, m1 - m0, M1 - M0, sum);

		madvise(p, len, MADV_DONTNEED);
	}
	munmap(p, len);
	return 0;
}

static int file_test(const char *path, size_t mb, int iters, int random)
{
	size_t len = mb << 20;
	int fd = open(path, O_RDWR | O_CREAT | O_TRUNC, 0644);
	if (fd < 0) {
		perror("open");
		return 1;
	}
	if (ftruncate(fd, len)) {
		perror("ftruncate");
		return 1;
	}
	char *w = malloc(1 << 20);
	memset(w, 0x5a, 1 << 20);
	for (size_t off = 0; off < len; off += 1 << 20) {
		if (write(fd, w, 1 << 20) != (1 << 20)) {
			perror("write");
			return 1;
		}
	}
	fsync(fd);
	free(w);

	for (int it = 0; it < iters; it++) {
		long m0, M0, m1, M1;
		posix_fadvise(fd, 0, 0, POSIX_FADV_DONTNEED);
		faults(&m0, &M0);
		uint64_t t0 = ns_now();
		char *p = mmap(NULL, len, PROT_READ, MAP_SHARED, fd, 0);
		if (p == MAP_FAILED) {
			perror("mmap file");
			return 1;
		}
		if (random) {
			posix_fadvise(fd, 0, 0, POSIX_FADV_RANDOM);
			madvise(p, len, MADV_RANDOM);
		}
		volatile uint64_t sum = 0;
		for (size_t i = 0; i < len; i += PAGE)
			sum += (unsigned char)p[i];
		munmap(p, len);
		uint64_t t1 = ns_now();
		faults(&m1, &M1);
		printf("file fault iter=%d ms=%.3f minflt=%ld majflt=%ld sum=%" PRIu64 "\n",
		       it, (t1 - t0) / 1e6, m1 - m0, M1 - M0, sum);
	}
	close(fd);
	return 0;
}

static int file_existing_test(const char *path, size_t mb, int iters)
{
	int fd = open(path, O_RDONLY);
	if (fd < 0) {
		perror("open");
		return 1;
	}
	struct stat st;
	if (fstat(fd, &st)) {
		perror("fstat");
		close(fd);
		return 1;
	}
	size_t len = (size_t)st.st_size;
	if (mb && (mb << 20) < len)
		len = mb << 20;

	for (int it = 0; it < iters; it++) {
		long m0, M0, m1, M1;
		faults(&m0, &M0);
		uint64_t t0 = ns_now();
		char *p = mmap(NULL, len, PROT_READ, MAP_SHARED, fd, 0);
		if (p == MAP_FAILED) {
			perror("mmap file");
			close(fd);
			return 1;
		}
		volatile uint64_t sum = 0;
		for (size_t i = 0; i < len; i += PAGE)
			sum += (unsigned char)p[i];
		munmap(p, len);
		uint64_t t1 = ns_now();
		faults(&m1, &M1);
		printf("file_existing fault iter=%d ms=%.3f minflt=%ld majflt=%ld bytes=%zu sum=%" PRIu64 "\n",
		       it, (t1 - t0) / 1e6, m1 - m0, M1 - M0, len, sum);
	}
	close(fd);
	return 0;
}

int main(int argc, char **argv)
{
	if (argc < 4) {
		fprintf(stderr, "usage: %s anon <mb> <iters> | file <mb> <iters> [path] | file_existing <mb|0> <iters> <path>\n", argv[0]);
		return 2;
	}
	size_t mb = strtoul(argv[2], NULL, 0);
	int iters = atoi(argv[3]);
	const char *cpu = getenv("BENCH_CPU");
	if (cpu) {
		cpu_set_t set;
		CPU_ZERO(&set);
		CPU_SET(atoi(cpu), &set);
		if (sched_setaffinity(0, sizeof(set), &set))
			perror("sched_setaffinity");
	}
	if (!strcmp(argv[1], "anon"))
		return anon_test(mb, iters);
	if (!strcmp(argv[1], "file"))
		return file_test(argc > 4 ? argv[4] : "/data/local/tmp/fault_bench_file",
				 mb, iters, 0);
	if (!strcmp(argv[1], "file_random"))
		return file_test(argc > 4 ? argv[4] : "/data/local/tmp/fault_bench_file",
				 mb, iters, 1);
	if (!strcmp(argv[1], "file_existing"))
		return file_existing_test(argc > 4 ? argv[4] : "/data/local/tmp/fault_bench_file",
					  mb, iters);
	fprintf(stderr, "unknown mode\n");
	return 2;
}
