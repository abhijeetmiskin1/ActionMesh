/*
 * actionmesh-procident: one process's kernel facts, for process-identity checks.
 *
 * Why a native helper at all
 * --------------------------
 * ActionMesh must decide "is the pid in this ledger row still the process we
 * started?" after a restart, when no asyncio handle remains. On Linux that answer
 * comes from /proc (boot id + start ticks). On macOS there is no /proc, and the
 * only trustworthy source is libproc:
 *
 *   - `ps -o lstart=` reports whole seconds. Two processes started in the same
 *     second are byte-identical, so a stale ledger row would match an unrelated
 *     newcomer and the agent would signal a process it does not own.
 *   - `kill(pid, 0)` answers "does this number exist", never "is it my process".
 *     It succeeds for a reused pid and for an unreaped zombie.
 *
 * proc_pidinfo(PROC_PIDTBSDINFO) returns the kernel's own record, including
 * pbi_start_tvsec/tvusec: a never-reused creation instant with microsecond
 * resolution. The package cannot call it directly -- `ctypes` and `cffi` are
 * banned package-wide by the security guard -- so this tiny helper is the bridge.
 *
 * Zombies
 * -------
 * libproc returns 0 bytes for a process that has exited but not been reaped, so the
 * record cannot distinguish it. That matters: an unreaped child still answers
 * kill(pid, 0), so a caller that saw only "no record" would have to guess between
 * "finished" and "invisible". It cannot guess, so the helper reports the zombie
 * explicitly, from the same kernel via ps, on the one pid it was asked about.
 *
 * Contract
 * --------
 *   argv: actionmesh-procident <pid>
 *   exit 0: one tab-separated line on stdout
 *           pid, ppid, uid, start_tvsec, start_tvusec, status, comm
 *           status is the numeric pbi_status; 5 (SZOMB) and 4 (SEXIT) mean finished.
 *   exit 3: the pid exists but has exited and is not yet reaped (a zombie).
 *   exit 1: the pid is not visible to this process (gone, or no permission).
 *           "Cannot see it" and "it does not exist" are the same answer to the
 *           only question asked, and both mean "no evidence".
 *   exit 2: bad invocation.
 *
 * The helper takes no address, opens no network, writes nothing, and reads one
 * record per call. It is not setuid and never will be.
 */
#include <libproc.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

/* True when the kernel reports the process as a zombie. Used only after libproc
 * returned no record, and only for the single pid this helper was asked about.
 *
 * `fork` + `execv` of an absolute path with a fixed argv -- never popen/popen-style
 * shell interpolation, which would make the pid a string that a shell parses. The
 * pid has already been validated as a positive integer above. */
static int is_zombie(int pid) {
    int fds[2];
    if (pipe(fds) != 0) {
        return 0;
    }
    pid_t child = fork();
    if (child < 0) {
        close(fds[0]);
        close(fds[1]);
        return 0;
    }
    if (child == 0) {
        char pid_arg[32];
        snprintf(pid_arg, sizeof(pid_arg), "%d", pid);
        dup2(fds[1], STDOUT_FILENO);
        close(fds[0]);
        close(fds[1]);
        execv("/bin/ps", (char *const[]){"ps", "-p", pid_arg, "-o", "stat=", NULL});
        _exit(127);
    }
    close(fds[1]);
    char state[64] = {0};
    ssize_t got = read(fds[0], state, sizeof(state) - 1);
    close(fds[0]);
    int status = 0;
    waitpid(child, &status, 0);
    if (got <= 0) {
        return 0;
    }
    return state[0] == 'Z' || state[0] == 'z';
}

int main(int argc, char **argv) {
    if (argc != 2) {
        return 2;
    }
    char *end = NULL;
    long pid = strtol(argv[1], &end, 10);
    if (end == argv[1] || pid <= 0 || pid > 2147483647L) {
        return 2;
    }
    struct proc_bsdinfo info;
    int read = proc_pidinfo((int)pid, PROC_PIDTBSDINFO, 0, &info, sizeof(info));
    if (read == (int)sizeof(info)) {
        printf("%d\t%d\t%d\t%llu\t%llu\t%u\t%s\n",
               info.pbi_pid,
               info.pbi_ppid,
               info.pbi_uid,
               (unsigned long long)info.pbi_start_tvsec,
               (unsigned long long)info.pbi_start_tvusec,
               info.pbi_status,
               info.pbi_comm);
        return 0;
    }
    /* libproc hides an exited-but-unreaped process. Say so rather than let the caller
     * conflate "finished" with "gone" or, worse, read it as alive. */
    if (is_zombie((int)pid)) {
        return 3;
    }
    return 1;
}
