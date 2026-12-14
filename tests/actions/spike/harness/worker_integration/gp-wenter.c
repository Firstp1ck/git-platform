/*
 * gp-wenter: enter the Worker domain or one workload step, then exec.
 *
 * Started by the guest supervisor (wsupervisor.py) as outer UID 0. It is the
 * Worker integration counterpart of confined/gp-enter.c, which stays
 * unchanged. Single-threaded on purpose: setns(CLONE_NEWNS) and unshare of a
 * user namespace require it. Nothing this program writes is evidence; the
 * supervisor traces the final exec and checks the executable itself.
 *
 * Usage:
 *   gp-wenter [--traceme] [--dry-run] step CGROUP NETNS_FD JOB RUNNER WORK TEMP WORKSPACE CWD -- PROG [ARG ...]
 *   gp-wenter [--traceme] [--dry-run] worker CGROUP NETNS_FD SHIMDIR RUNNER HOSTS WSRC WORKSPACE UID GID
 *             [--allow PATH ...] -- PROG [ARG ...]
 *   gp-wenter [--traceme] [--dry-run] landlock-exec [--allow PATH ...] -- PROG [ARG ...]
 *
 * step:   workload root on a fresh tmpfs. /usr read-only; the workload's own
 *         /etc, /root, /home, /var, /opt, /srv and /usr/local from JOB/wroot;
 *         JOB/workspace read-write at the Worker's WORKSPACE path; JOB/wtree+TEMP
 *         read-write at the Worker's TEMP path; WORK/_actions and
 *         RUNNER/externals/node24 read-only at their own paths. Job network
 *         namespace, user namespace 0 -> 100000, no_new_privs, cwd CWD.
 * worker: Worker domain. Worker network namespace; own mount namespace in
 *         which SHIMDIR (gp-wlaunch as node, plus its configuration) covers
 *         RUNNER/externals/node24/bin and HOSTS covers /etc/hosts; WSRC
 *         read-only, nosymfollow, noexec at WORKSPACE; credentials UID:GID
 *         with no supplementary groups; no_new_privs; a Landlock ruleset that
 *         allows executing only beneath the --allow paths.
 * landlock-exec: no_new_privs and the Landlock exec allowlist only. Needs no
 *         privilege; the offline tests use it.
 *
 * --traceme makes the parent (the supervisor) the tracer and stops before any
 * setup, so the supervisor can spawn without running Python code between fork
 * and exec, check this program's inode at the stop, and see the final exec as
 * a PTRACE_EVENT_EXEC.
 *
 * --dry-run prints every operation as one line on stdout and performs none,
 * so the offline tests can check the plan without privileges.
 *
 * fd 3 is a status pipe (diagnostics only) when open. Exit status: 126 when
 * setup fails, 127 when the final execve fails, 2 on a usage error.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <linux/landlock.h>
#include <sched.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <signal.h>
#include <sys/prctl.h>
#include <sys/ptrace.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#define STATUS_FD 3
#define UID_BASE 100000
#define ID_COUNT 65536
#define MAX_ALLOW 32
#ifndef SYS_landlock_create_ruleset
#define SYS_landlock_create_ruleset 444
#define SYS_landlock_add_rule 445
#define SYS_landlock_restrict_self 446
#endif

static int dry;
static const char *stage = "start";
extern char **environ;

static void report(const char *fmt, ...)
{
	char buf[512];
	va_list ap;
	va_start(ap, fmt);
	int n = vsnprintf(buf, sizeof buf, fmt, ap);
	va_end(ap);
	if (n > 0 && fcntl(STATUS_FD, F_GETFD) >= 0)
		(void)!write(STATUS_FD, buf, (size_t)n < sizeof buf ? (size_t)n : sizeof buf - 1);
}

static void fail(void)
{
	int saved = errno;
	report("fail stage=%s errno=%d\n", stage, saved);
	if (dry)
		fprintf(stderr, "fail stage=%s errno=%d\n", stage, saved);
	_exit(126);
}

#define CHECK(expr) do { if ((expr) < 0) fail(); } while (0)

static void plan(const char *fmt, ...)
{
	va_list ap;
	va_start(ap, fmt);
	vprintf(fmt, ap);
	va_end(ap);
	putchar('\n');
}

static void join(char *out, size_t size, const char *a, const char *b)
{
	if ((size_t)snprintf(out, size, "%s%s", a, b) >= size) {
		errno = ENAMETOOLONG;
		fail();
	}
}

/* Absolute, no "..", no "//", no trailing slash: paths come from the supervisor's fixed layout. */
static void check_path(const char *p)
{
	stage = p;
	if (p[0] != '/' || strstr(p, "/..") || strstr(p, "//") || (strlen(p) > 1 && p[strlen(p) - 1] == '/')) {
		errno = EINVAL;
		fail();
	}
}

static void mkdir_p(const char *root, const char *dir)
{
	char target[4096];
	join(target, sizeof target, root, dir);
	if (dry) {
		plan("mkdir %s", dir);
		return;
	}
	for (char *p = target + strlen(root) + 1; *p; p++) {
		if (*p == '/') {
			*p = 0;
			if (mkdir(target, 0755) < 0 && errno != EEXIST)
				fail();
			*p = '/';
		}
	}
	if (mkdir(target, 0755) < 0 && errno != EEXIST)
		fail();
}

static void do_mount(const char *src, const char *dst, const char *type, unsigned long flags, const char *data)
{
	if (dry) {
		plan("mount %s %s %s 0x%lx %s", src ? src : "-", dst, type ? type : "-", flags, data ? data : "-");
		return;
	}
	CHECK(mount(src, dst, type, flags, data));
}

/* Bind src at root+dst and remount with the given extra flags; ro adds MS_RDONLY. */
static void bind(const char *src, const char *root, const char *dst, int ro, unsigned long extra)
{
	char target[4096];
	join(target, sizeof target, root, dst);
	stage = dst;
	if (dry) {
		plan("bind %s %s %s 0x%lx", src, dst, ro ? "ro" : "rw", extra);
		return;
	}
	CHECK(mount(src, target, NULL, MS_BIND | MS_REC, NULL));
	unsigned long flags = MS_BIND | MS_REMOUNT | MS_NOSUID | MS_NODEV | extra | (ro ? MS_RDONLY : 0);
	CHECK(mount(NULL, target, NULL, flags, NULL));
}

static void write_file(const char *file, const char *text)
{
	if (dry) {
		plan("write %s %s", file, text);
		return;
	}
	int fd = open(file, O_WRONLY | O_CLOEXEC);
	if (fd < 0)
		fail();
	size_t len = strlen(text);
	if (write(fd, text, len) != (ssize_t)len)
		fail();
	close(fd);
}

static void enter_cgroup_and_net(const char *cgroup, int netns)
{
	char file[4096];
	check_path(cgroup);
	stage = "cgroup";
	join(file, sizeof file, cgroup, "/cgroup.procs");
	write_file(file, "0");
	stage = "netns";
	if (dry) {
		plan("setns net fd=%d", netns);
	} else {
		CHECK(setns(netns, CLONE_NEWNET));
		close(netns);
	}
	stage = "mntns";
	if (dry) {
		plan("unshare mnt");
	} else {
		CHECK(unshare(CLONE_NEWNS));
	}
	do_mount(NULL, "/", NULL, MS_REC | MS_PRIVATE, NULL);
}

static void landlock(char **allow, int count)
{
	stage = "landlock";
	if (dry) {
		for (int i = 0; i < count; i++)
			plan("landlock allow-exec %s", allow[i]);
		plan("no_new_privs");
		plan("landlock restrict");
		return;
	}
	CHECK(prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0));
	struct landlock_ruleset_attr attr = {.handled_access_fs = LANDLOCK_ACCESS_FS_EXECUTE};
	int ruleset = (int)syscall(SYS_landlock_create_ruleset, &attr, sizeof attr, 0);
	CHECK(ruleset);
	for (int i = 0; i < count; i++) {
		stage = allow[i];
		int fd = open(allow[i], O_PATH | O_CLOEXEC);
		CHECK(fd);
		struct stat st;
		CHECK(fstat(fd, &st));
		/* A regular file may only carry the execute right itself. */
		struct landlock_path_beneath_attr rule = {.allowed_access = LANDLOCK_ACCESS_FS_EXECUTE, .parent_fd = fd};
		CHECK(syscall(SYS_landlock_add_rule, ruleset, LANDLOCK_RULE_PATH_BENEATH, &rule, 0));
		close(fd);
	}
	stage = "landlock-restrict";
	CHECK(syscall(SYS_landlock_restrict_self, ruleset, 0));
	close(ruleset);
}

static void finish(const char *cwd, char **prog)
{
	stage = "chdir";
	if (dry) {
		plan("chdir %s", cwd);
		for (char **a = prog; *a; a++)
			printf("%s%s", a == prog ? "exec " : " ", *a);
		putchar('\n');
		fflush(stdout);
		_exit(0);
	}
	CHECK(chdir(cwd));
	stage = "exec";
	report("exec %s\n", prog[0]);
	execve(prog[0], prog, environ);
	report("exec-failed errno=%d\n", errno);
	_exit(127);
}

static void devices(const char *root)
{
	static const char *const names[] = {"null", "zero", "full", "random", "urandom", "tty", NULL};
	char src[64], dst[4096];
	for (const char *const *d = names; *d; d++) {
		snprintf(src, sizeof src, "/dev/%s", *d);
		join(dst, sizeof dst, root, src);
		stage = *d;
		if (dry) {
			plan("device %s", src);
			continue;
		}
		int fd = open(dst, O_CREAT | O_WRONLY | O_CLOEXEC, 0600);
		if (fd < 0)
			fail();
		close(fd);
		CHECK(mount(src, dst, NULL, MS_BIND, NULL));
		CHECK(mount(NULL, dst, NULL, MS_BIND | MS_REMOUNT | MS_NOSUID | MS_NOEXEC, NULL));
	}
}

static void user_namespace(void)
{
	stage = "userns";
	if (dry) {
		plan("userns 0 %d %d", UID_BASE, ID_COUNT);
		plan("unshare mnt uts ipc cgroup");
		plan("no_new_privs");
		return;
	}
	int go[2];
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
		const char *files[] = {"uid_map", "gid_map"};
		for (int i = 0; i < 2; i++) {
			snprintf(f, sizeof f, "/proc/%d/%s", (int)self, files[i]);
			int fd = open(f, O_WRONLY | O_CLOEXEC);
			if (fd < 0 || write(fd, map, strlen(map)) < 0)
				_exit(2 + i);
			close(fd);
		}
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
}

static int inside(const char *path, const char *root)
{
	size_t n = strlen(root);
	return strncmp(path, root, n) == 0 && (path[n] == 0 || path[n] == '/');
}

static void step_mode(char **a, char **prog)
{
	const char *cgroup = a[0], *job = a[2], *runner = a[3], *work = a[4], *temp = a[5];
	const char *workspace = a[6], *cwd = a[7];
	int netns = atoi(a[1]);
	for (int i = 2; i < 8; i++)
		check_path(a[i]);
	/* A Worker path under a rebound tree would be hidden by that bind. */
	static const char *const rebound[] = {
		"/usr", "/etc", "/root", "/home", "/var", "/opt", "/srv", "/tmp", "/proc", "/dev", "/run", "/mnt", NULL,
	};
	for (int i = 3; i < 7; i++) {
		for (const char *const *r = rebound; *r; r++) {
			if (inside(a[i], *r)) {
				stage = a[i];
				errno = EXDEV;
				fail();
			}
		}
	}
	stage = "cwd";
	if (!inside(cwd, workspace)) {
		errno = EPERM;
		fail();
	}
	char root[4096], src[4096], file[4096], actions[4096], node[4096];
	enter_cgroup_and_net(cgroup, netns);
	join(root, sizeof root, job, "/mnt/root");
	stage = "root";
	if (!dry && mkdir(root, 0755) < 0 && errno != EEXIST)
		fail();
	do_mount("gp-root", root, "tmpfs", MS_NOSUID | MS_NODEV, "mode=0755,size=4m");
	static const char *const skeleton[] = {
		"/usr", "/etc", "/root", "/home", "/var", "/opt", "/srv", "/tmp", "/proc", "/dev", "/run", "/.old", NULL,
	};
	for (const char *const *d = skeleton; *d; d++)
		mkdir_p(root, *d);
	join(actions, sizeof actions, work, "/_actions");
	join(node, sizeof node, runner, "/externals/node24");
	const char *mounts[] = {workspace, temp, actions, node, NULL};
	for (const char *const *d = mounts; *d; d++)
		mkdir_p(root, *d);
	static const char *const links[][2] = {
		{"usr/bin", "/bin"}, {"usr/bin", "/sbin"}, {"usr/lib", "/lib"}, {"usr/lib", "/lib64"},
	};
	for (size_t i = 0; i < sizeof links / sizeof links[0]; i++) {
		join(file, sizeof file, root, links[i][1]);
		stage = links[i][1];
		if (dry)
			plan("symlink %s %s", links[i][0], links[i][1]);
		else
			CHECK(symlink(links[i][0], file));
	}
	bind("/usr", root, "/usr", 1, 0);
	static const char *const writable[][2] = {
		{"/wroot/usrlocal", "/usr/local"}, {"/wroot/etc", "/etc"}, {"/wroot/root", "/root"},
		{"/wroot/home", "/home"}, {"/wroot/var", "/var"}, {"/wroot/opt", "/opt"}, {"/wroot/srv", "/srv"},
	};
	for (size_t i = 0; i < sizeof writable / sizeof writable[0]; i++) {
		join(src, sizeof src, job, writable[i][0]);
		bind(src, root, writable[i][1], 0, 0);
	}
	join(src, sizeof src, job, "/workspace");
	bind(src, root, workspace, 0, 0);
	/* JOB/wtree mirrors the Worker paths, so the supervisor stages command files at the same relative path. */
	char wtree[4096];
	join(wtree, sizeof wtree, job, "/wtree");
	join(src, sizeof src, wtree, temp);
	bind(src, root, temp, 0, 0);
	bind(actions, root, actions, 1, 0);
	bind(node, root, node, 1, 0);
	join(file, sizeof file, root, "/tmp");
	stage = "tmp";
	do_mount("gp-tmp", file, "tmpfs", MS_NOSUID | MS_NODEV, "mode=1777,size=256m");
	stage = "proc";
	join(file, sizeof file, root, "/proc");
	do_mount("proc", file, "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC, "hidepid=invisible");
	stage = "dev";
	join(file, sizeof file, root, "/dev");
	do_mount("gp-dev", file, "tmpfs", MS_NOSUID | MS_NOEXEC, "mode=0755,size=64k");
	devices(root);
	static const char *const devlinks[][2] = {
		{"/proc/self/fd", "/dev/fd"}, {"/proc/self/fd/0", "/dev/stdin"},
		{"/proc/self/fd/1", "/dev/stdout"}, {"/proc/self/fd/2", "/dev/stderr"},
	};
	for (size_t i = 0; i < sizeof devlinks / sizeof devlinks[0]; i++) {
		join(file, sizeof file, root, devlinks[i][1]);
		stage = devlinks[i][1];
		if (dry)
			plan("symlink %s %s", devlinks[i][0], devlinks[i][1]);
		else
			CHECK(symlink(devlinks[i][0], file));
	}
	stage = "pivot";
	join(file, sizeof file, root, "/.old");
	if (dry) {
		plan("pivot_root %s", root);
	} else {
		CHECK(syscall(SYS_pivot_root, root, file));
		CHECK(chdir("/"));
		CHECK(umount2("/.old", MNT_DETACH));
		CHECK(rmdir("/.old"));
	}
	do_mount(NULL, "/", NULL, MS_BIND | MS_REMOUNT | MS_RDONLY | MS_NOSUID | MS_NODEV, NULL);
	user_namespace();
	finish(cwd, prog);
}

static void worker_mode(char **a, char **allow, int allowed, char **prog)
{
	const char *cgroup = a[0], *shimdir = a[2], *runner = a[3], *hosts = a[4], *wsrc = a[5];
	const char *workspace = a[6];
	int netns = atoi(a[1]);
	char *end;
	errno = 0;
	unsigned long uid = strtoul(a[7], &end, 10);
	if (errno || *end || uid == 0 || uid >= UID_BASE)
		goto usage;
	unsigned long gid = strtoul(a[8], &end, 10);
	if (errno || *end || gid == 0 || gid >= UID_BASE)
		goto usage;
	for (int i = 2; i < 7; i++)
		check_path(a[i]);
	char bin[4096];
	enter_cgroup_and_net(cgroup, netns);
	join(bin, sizeof bin, runner, "/externals/node24/bin");
	bind(shimdir, "", bin, 1, 0);
	bind(hosts, "", "/etc/hosts", 1, 0);
	if (!dry)
		mkdir_p("", workspace);
	bind(wsrc, "", workspace, 1, MS_NOEXEC | MS_NOSYMFOLLOW);
	stage = "creds";
	if (dry) {
		plan("creds %lu %lu", uid, gid);
	} else {
		CHECK(setgroups(0, NULL));
		CHECK(setresgid((gid_t)gid, (gid_t)gid, (gid_t)gid));
		CHECK(setresuid((uid_t)uid, (uid_t)uid, (uid_t)uid));
	}
	landlock(allow, allowed);
	finish(runner, prog);
usage:
	fprintf(stderr, "gp-wenter: invalid uid or gid\n");
	_exit(2);
}

int main(int argc, char **argv)
{
	int i = 1;
	if (i < argc && strcmp(argv[i], "--traceme") == 0) {
		if (ptrace(PTRACE_TRACEME, 0, NULL, NULL) != 0 || raise(SIGSTOP) != 0)
			return 126;
		i++;
	}
	if (i < argc && strcmp(argv[i], "--dry-run") == 0) {
		dry = 1;
		i++;
	}
	if (fcntl(STATUS_FD, F_GETFD) >= 0)
		(void)fcntl(STATUS_FD, F_SETFD, FD_CLOEXEC);
	if (i >= argc)
		goto usage;
	const char *mode = argv[i++];
	int fixed = strcmp(mode, "step") == 0 ? 8 : strcmp(mode, "worker") == 0 ? 9 :
		strcmp(mode, "landlock-exec") == 0 ? 0 : -1;
	if (fixed < 0 || argc - i < fixed)
		goto usage;
	char **a = argv + i;
	i += fixed;
	char *allow[MAX_ALLOW];
	int allowed = 0;
	while (i < argc && strcmp(argv[i], "--allow") == 0) {
		if (i + 1 >= argc || allowed == MAX_ALLOW || strcmp(mode, "step") == 0)
			goto usage;
		check_path(argv[i + 1]);
		allow[allowed++] = argv[i + 1];
		i += 2;
	}
	if (i >= argc || strcmp(argv[i], "--") != 0 || i + 1 >= argc)
		goto usage;
	char **prog = argv + i + 1;
	check_path(prog[0]);
	if (strcmp(mode, "step") == 0)
		step_mode(a, prog);
	if (strcmp(mode, "worker") == 0)
		worker_mode(a, allow, allowed, prog);
	landlock(allow, allowed);
	char cwd[4096];
	if (!getcwd(cwd, sizeof cwd))
		fail();
	finish(cwd, prog);
usage:
	fprintf(stderr, "usage: gp-wenter [--dry-run] step|worker|landlock-exec ... -- PROG [ARG ...]\n");
	return 2;
}
