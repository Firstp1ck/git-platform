/*
 * gp-enter: build one confined workload step and exec its shell.
 *
 * Started by the guest supervisor as outer UID 0, already traced with
 * PTRACE_O_TRACEEXEC. The supervisor treats only the exec of the step shell
 * (the second exec stop) as launch evidence; nothing this program writes is
 * evidence. Single-threaded on purpose: setns(CLONE_NEWNS) and unshare of a
 * user namespace require it.
 *
 * Usage: gp-enter CGROUP_DIR NETNS_FD JOB_DIR STEP_ID -- SHELL [ARG ...]
 *
 * fd 3 is a status pipe (diagnostics only); fd NETNS_FD holds the job
 * network namespace. Both are closed before exec. The environment is passed
 * through unchanged from the supervisor.
 *
 * Exit status: 126 when setup fails, 127 when the final execve fails. The
 * status pipe names the stage and errno in both cases.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <sched.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#define STATUS_FD 3
#define UID_BASE 100000
#define ID_COUNT 65536

static const char *stage = "start";

static void report(const char *fmt, ...)
{
	char buf[512];
	va_list ap;
	va_start(ap, fmt);
	int n = vsnprintf(buf, sizeof buf, fmt, ap);
	va_end(ap);
	if (n > 0)
		(void)!write(STATUS_FD, buf, (size_t)n < sizeof buf ? (size_t)n : sizeof buf - 1);
}

static void fail(void)
{
	report("fail stage=%s errno=%d\n", stage, errno);
	_exit(126);
}

#define CHECK(expr) do { if ((expr) < 0) fail(); } while (0)

static void path(char *out, size_t size, const char *a, const char *b)
{
	if ((size_t)snprintf(out, size, "%s%s", a, b) >= size) {
		errno = ENAMETOOLONG;
		fail();
	}
}

static void bind(const char *src, const char *root, const char *dst, int readonly)
{
	char target[4096];
	path(target, sizeof target, root, dst);
	stage = dst;
	CHECK(mount(src, target, NULL, MS_BIND | MS_REC, NULL));
	unsigned long flags = MS_BIND | MS_REMOUNT | MS_NOSUID | MS_NODEV | (readonly ? MS_RDONLY : 0);
	CHECK(mount(NULL, target, NULL, flags, NULL));
}

static void mkdirs(const char *root, const char *const *dirs)
{
	char target[4096];
	for (; *dirs; dirs++) {
		path(target, sizeof target, root, *dirs);
		stage = *dirs;
		if (mkdir(target, 0755) < 0 && errno != EEXIST)
			fail();
	}
}

static void write_file(const char *file, const char *text)
{
	int fd = open(file, O_WRONLY | O_CLOEXEC);
	if (fd < 0)
		fail();
	size_t len = strlen(text);
	if (write(fd, text, len) != (ssize_t)len)
		fail();
	close(fd);
}

static void device(const char *root, const char *name)
{
	char src[64], dst[4096];
	snprintf(src, sizeof src, "/dev/%s", name);
	path(dst, sizeof dst, root, src);
	stage = name;
	int fd = open(dst, O_CREAT | O_WRONLY | O_CLOEXEC, 0600);
	if (fd < 0)
		fail();
	close(fd);
	CHECK(mount(src, dst, NULL, MS_BIND, NULL));
	CHECK(mount(NULL, dst, NULL, MS_BIND | MS_REMOUNT | MS_NOSUID | MS_NOEXEC, NULL));
}

int main(int argc, char **argv)
{
	if (argc < 7 || strcmp(argv[5], "--") != 0) {
		report("fail stage=usage errno=0\n");
		return 126;
	}
	const char *cgroup = argv[1];
	int netns = atoi(argv[2]);
	const char *job = argv[3];
	const char *step = argv[4];
	char **shell = argv + 6;
	char root[4096], src[4096], file[4096];

	CHECK(fcntl(STATUS_FD, F_SETFD, FD_CLOEXEC));

	stage = "cgroup";
	path(file, sizeof file, cgroup, "/cgroup.procs");
	write_file(file, "0\n");

	stage = "netns";
	CHECK(setns(netns, CLONE_NEWNET));
	close(netns);

	stage = "mntns";
	CHECK(unshare(CLONE_NEWNS));
	CHECK(mount(NULL, "/", NULL, MS_REC | MS_PRIVATE, NULL));

	path(root, sizeof root, job, "/mnt/root");
	stage = "root";
	if (mkdir(root, 0755) < 0 && errno != EEXIST)
		fail();
	CHECK(mount("gp-root", root, "tmpfs", MS_NOSUID | MS_NODEV, "mode=0755,size=1m"));
	static const char *const skeleton[] = {
		"/usr", "/etc", "/root", "/home", "/var", "/opt", "/srv", "/workspace", "/gp",
		"/gp/out", "/gp/steps", "/gp/fixture", "/gp/bin", "/tmp", "/proc", "/dev", "/run",
		"/run/gp-broker", "/mnt", "/.old", NULL,
	};
	mkdirs(root, skeleton);
	static const char *const links[][2] = {
		{"usr/bin", "/bin"}, {"usr/bin", "/sbin"}, {"usr/lib", "/lib"}, {"usr/lib", "/lib64"},
	};
	for (size_t i = 0; i < sizeof links / sizeof links[0]; i++) {
		path(file, sizeof file, root, links[i][1]);
		stage = links[i][1];
		CHECK(symlink(links[i][0], file));
	}

	bind("/usr", root, "/usr", 1);
	static const char *const writable[][2] = {
		{"/wroot/usrlocal", "/usr/local"}, {"/wroot/etc", "/etc"}, {"/wroot/root", "/root"},
		{"/wroot/home", "/home"}, {"/wroot/var", "/var"}, {"/wroot/opt", "/opt"},
		{"/wroot/srv", "/srv"}, {"/workspace", "/workspace"},
	};
	for (size_t i = 0; i < sizeof writable / sizeof writable[0]; i++) {
		path(src, sizeof src, job, writable[i][0]);
		bind(src, root, writable[i][1], 0);
	}
	snprintf(file, sizeof file, "/stepout/%s", step);
	path(src, sizeof src, job, file);
	bind(src, root, "/gp/out", 0);
	path(src, sizeof src, job, "/steps");
	bind(src, root, "/gp/steps", 1);
	path(src, sizeof src, job, "/fixture");
	bind(src, root, "/gp/fixture", 1);
	path(src, sizeof src, job, "/fixture/bin");
	bind(src, root, "/gp/bin", 1);
	bind("/run/gp-broker", root, "/run/gp-broker", 1);

	path(file, sizeof file, root, "/tmp");
	stage = "tmp";
	CHECK(mount("gp-tmp", file, "tmpfs", MS_NOSUID | MS_NODEV, "mode=1777,size=256m"));
	stage = "proc";
	path(file, sizeof file, root, "/proc");
	CHECK(mount("proc", file, "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC, "hidepid=invisible"));
	stage = "dev";
	path(file, sizeof file, root, "/dev");
	CHECK(mount("gp-dev", file, "tmpfs", MS_NOSUID | MS_NOEXEC, "mode=0755,size=64k"));
	static const char *const devices[] = {"null", "zero", "full", "random", "urandom", "tty", NULL};
	for (const char *const *d = devices; *d; d++)
		device(root, *d);
	static const char *const devlinks[][2] = {
		{"/proc/self/fd", "/dev/fd"}, {"/proc/self/fd/0", "/dev/stdin"},
		{"/proc/self/fd/1", "/dev/stdout"}, {"/proc/self/fd/2", "/dev/stderr"},
	};
	for (size_t i = 0; i < sizeof devlinks / sizeof devlinks[0]; i++) {
		path(file, sizeof file, root, devlinks[i][1]);
		stage = devlinks[i][1];
		CHECK(symlink(devlinks[i][0], file));
	}
	path(file, sizeof file, root, "/dev/shm");
	stage = "shm";
	CHECK(mkdir(file, 01777));
	CHECK(mount("gp-shm", file, "tmpfs", MS_NOSUID | MS_NODEV | MS_NOEXEC, "mode=1777,size=64m"));

	stage = "pivot";
	path(file, sizeof file, root, "/.old");
	CHECK(syscall(SYS_pivot_root, root, file));
	CHECK(chdir("/"));
	CHECK(umount2("/.old", MNT_DETACH));
	CHECK(rmdir("/.old"));
	CHECK(mount(NULL, "/", NULL, MS_BIND | MS_REMOUNT | MS_RDONLY | MS_NOSUID | MS_NODEV, NULL));

	/* The helper stays in the initial user namespace to write the maps. */
	int go[2];
	stage = "userns";
	CHECK(pipe2(go, O_CLOEXEC));
	pid_t self = getpid();
	pid_t helper = fork();
	CHECK(helper);
	if (helper == 0) {
		char c, map[64], f[64];
		close(go[1]);
		if (read(go[0], &c, 1) != 1)
			_exit(1);
		snprintf(map, sizeof map, "0 %d %d\n", UID_BASE, ID_COUNT);
		snprintf(f, sizeof f, "/proc/%d/uid_map", (int)self);
		int fd = open(f, O_WRONLY | O_CLOEXEC);
		if (fd < 0 || write(fd, map, strlen(map)) < 0)
			_exit(2);
		close(fd);
		snprintf(f, sizeof f, "/proc/%d/gid_map", (int)self);
		fd = open(f, O_WRONLY | O_CLOEXEC);
		if (fd < 0 || write(fd, map, strlen(map)) < 0)
			_exit(3);
		close(fd);
		_exit(0);
	}
	close(go[0]);
	CHECK(unshare(CLONE_NEWUSER));
	CHECK(write(go[1], "g", 1));
	close(go[1]);
	int status = 0;
	CHECK(waitpid(helper, &status, 0));
	if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
		errno = WIFEXITED(status) ? WEXITSTATUS(status) : EINTR;
		stage = "idmap";
		fail();
	}
	stage = "creds";
	CHECK(setresgid(0, 0, 0));
	CHECK(setgroups(0, NULL));
	CHECK(setresuid(0, 0, 0));
	stage = "workload-ns";
	CHECK(unshare(CLONE_NEWNS | CLONE_NEWUTS | CLONE_NEWIPC | CLONE_NEWCGROUP));
	CHECK(prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0));
	CHECK(chdir("/workspace"));

	stage = "exec";
	report("exec %s\n", shell[0]);
	extern char **environ;
	execve(shell[0], shell, environ);
	report("exec-failed errno=%d\n", errno);
	_exit(127);
}
