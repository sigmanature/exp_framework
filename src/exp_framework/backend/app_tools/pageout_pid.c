#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <unistd.h>
#include <fcntl.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <sys/types.h>

#ifndef __NR_pidfd_open
#define __NR_pidfd_open 434
#endif
#ifndef __NR_process_madvise
#define __NR_process_madvise 440
#endif
#ifndef MADV_PAGEOUT
#define MADV_PAGEOUT 21
#endif

static const char *skip_path(const char *p)
{
	if (!p || !*p)
		return NULL;
	if (p[0] == '[') {
		if (!strncmp(p, "[vvar", 5) || !strncmp(p, "[vdso", 5) ||
		    !strncmp(p, "[vsyscall", 9))
			return NULL;
	}
	return p;
}

int main(int argc, char **argv)
{
	unsigned long long total = 0;
	long long limit = 0;
	int calls = 0, errs = 0;
	char path[64], line[512];
	FILE *f;
	int pid, pidfd;

	if (argc < 2) {
		fprintf(stderr, "usage: %s <pid> [max_bytes]\n", argv[0]);
		return 1;
	}
	pid = atoi(argv[1]);
	if (argc > 2)
		limit = atoll(argv[2]);
	if (argc >= 5) {
		unsigned long long s = strtoull(argv[3], NULL, 0);
		unsigned long long e = strtoull(argv[4], NULL, 0);
		struct iovec iov = { .iov_base = (void *)s, .iov_len = e - s };
		long rr;

		pidfd = syscall(__NR_pidfd_open, pid, 0);
		if (pidfd < 0) {
			perror("pidfd_open");
			return 1;
		}
		errno = 0;
		rr = syscall(__NR_process_madvise, pidfd, &iov, 1,
			     MADV_PAGEOUT, 0);
		printf("range %llx-%llx ret=%ld errno=%d\n", s, e, rr, errno);
		close(pidfd);
		return 0;
	}

	pidfd = syscall(__NR_pidfd_open, pid, 0);
	if (pidfd < 0) {
		perror("pidfd_open");
		return 1;
	}

	snprintf(path, sizeof(path), "/proc/%d/maps", pid);
	f = fopen(path, "r");
	if (!f) {
		perror(path);
		close(pidfd);
		return 1;
	}

	while (fgets(line, sizeof(line), f)) {
		unsigned long long start, end, off, ino;
		char perms[8], dev[16];
		const char *p;
		int consumed = 0;
		size_t len;
		struct iovec iov;
		long r;

		if (sscanf(line, "%llx-%llx %7s %llx %15s %llu%n",
			   &start, &end, perms, &off, dev, &ino,
			   &consumed) < 6)
			continue;
		p = line + consumed;
		while (*p == ' ' || *p == '\t')
			p++;
		p = skip_path(p);
		if (!p)
			continue;
		if (p[0] != '\0' && p[0] != '\n' && p[0] != '[')
			continue;	/* Skip file-backed mappings. */

		if (limit && total >= (unsigned long long)limit)
			break;
		len = (size_t)(end - start);
		if (limit && total + len > (unsigned long long)limit)
			len = (size_t)((unsigned long long)limit - total);

		iov.iov_base = (void *)(unsigned long)start;
		iov.iov_len = len;
		r = syscall(__NR_process_madvise, pidfd, &iov, 1,
			    MADV_PAGEOUT, 0);
		if (r < 0) {
			fprintf(stderr, "process_madvise %llx-%llx: %s\n",
				start, end, strerror(errno));
			errs++;
			if (errno == EPERM || errno == EACCES)
				break;
			continue;
		}
		total += (unsigned long long)r;
		calls++;
	}
	fclose(f);
	close(pidfd);
	printf("pageout: calls=%d bytes=%llu errs=%d\n", calls, total, errs);
	return 0;
}
