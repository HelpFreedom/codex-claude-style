// Linux process supervision for one private, non-daemon Codex run.
package main

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"
)

func main() {
	if len(os.Args) == 2 && os.Args[1] == "--interview-cleanup" {
		if err := destroy(); err != nil {
			fmt.Fprintln(os.Stderr, err)
		}
		os.Exit(1)
	}
	if len(os.Args) > 2 && os.Args[1] == "--interview-worker" {
		os.Exit(supervise(os.Args[2:]))
	}
	self, err := os.Executable()
	if err == nil {
		self, err = filepath.EvalSymlinks(self)
	}
	if err == nil {
		args := []string{"python3", "-I", filepath.Join(filepath.Dir(self), "companion.pyz"), self}
		err = syscall.Exec("/usr/bin/python3", append(args, os.Args[1:]...), os.Environ())
	}
	fmt.Fprintln(os.Stderr, err)
	os.Exit(1)
}

// The handle is acquired before checking parentage. On this Linux version Go
// uses pidfds. A recycled PID must never receive a signal for an old worker.
type heldProcess struct {
	proc *os.Process
	ours bool
}

type tree struct {
	held map[int]heldProcess
}

func tasks(pid int) ([]os.DirEntry, error) {
	return os.ReadDir(fmt.Sprintf("/proc/%d/task", pid))
}

func stat(pid, tid int) (byte, int, error) {
	data, err := os.ReadFile(fmt.Sprintf("/proc/%d/task/%d/stat", pid, tid))
	if err != nil {
		return 0, 0, err
	}
	n := strings.LastIndexByte(string(data), ')')
	fields := strings.Fields(string(data[n+1:]))
	if n < 0 || len(fields) < 2 || len(fields[0]) != 1 {
		return 0, 0, fmt.Errorf("invalid proc stat for %d", tid)
	}
	parent, err := strconv.Atoi(fields[1])
	return fields[0][0], parent, err
}

func gone(err error) bool {
	return os.IsNotExist(err) || errors.Is(err, syscall.ESRCH) || errors.Is(err, os.ErrProcessDone)
}

func stopped(pid int) (bool, error) {
	ts, err := tasks(pid)
	if err != nil {
		return false, err
	}
	for _, entry := range ts {
		tid, err := strconv.Atoi(entry.Name())
		if err != nil {
			return false, err
		}
		state, _, err := stat(pid, tid)
		if gone(err) {
			continue
		}
		if err != nil || !strings.ContainsRune("TtZX", rune(state)) {
			return false, err
		}
	}
	return true, nil
}

func children(pid int) ([]int, error) {
	ts, err := tasks(pid)
	if err != nil {
		return nil, err
	}
	var result []int
	for _, entry := range ts {
		data, err := os.ReadFile(fmt.Sprintf("/proc/%d/task/%s/children", pid, entry.Name()))
		if gone(err) {
			continue
		}
		if err != nil {
			return nil, err
		}
		for _, field := range strings.Fields(string(data)) {
			child, err := strconv.Atoi(field)
			if err != nil {
				return nil, err
			}
			result = append(result, child)
		}
	}
	return result, nil
}

// Only descend through stopped parents. Re-scan the subreaper after each pass
// to catch children adopted during a parent exit, including double forks.
func (t *tree) freeze(ctx context.Context) error {
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		added, unsettled := false, false
		queue := []int{os.Getpid()}
		seen := make(map[int]bool)
		for len(queue) != 0 {
			parent := queue[0]
			queue = queue[1:]
			if seen[parent] {
				continue
			}
			seen[parent] = true
			kids, err := children(parent)
			if gone(err) {
				unsettled = true
				continue
			}
			if err != nil {
				return err
			}
			for _, pid := range kids {
				h, known := t.held[pid]
				if !known {
					proc, err := os.FindProcess(pid)
					if err != nil {
						return err
					}
					if err := proc.WithHandle(func(uintptr) {}); err != nil {
						proc.Release()
						if gone(err) {
							unsettled = true
							continue
						}
						return fmt.Errorf("pidfd for %d: %w", pid, err)
					}
					_, actualParent, err := stat(pid, pid)
					if gone(err) || actualParent != parent && err == nil {
						proc.Release()
						unsettled = true
						continue
					}
					if err != nil {
						proc.Release()
						return err
					}
					fullStop, err := stopped(pid)
					if gone(err) {
						proc.Release()
						unsettled = true
						continue
					}
					if err != nil {
						proc.Release()
						return err
					}
					h = heldProcess{proc, !fullStop}
					t.held[pid] = h
					added = true
				}
				if h.ours {
					if err := h.proc.Signal(syscall.SIGSTOP); err != nil && !gone(err) {
						return err
					}
				}
				settled, err := stopped(pid)
				if err != nil && !gone(err) {
					return err
				}
				if settled {
					queue = append(queue, pid)
				} else {
					unsettled = true
				}
			}
		}
		if !added && !unsettled {
			return nil
		}
		// Poll kernel stop acknowledgement, never a timeout that opens the gate.
		time.Sleep(time.Millisecond)
	}
}

func (t *tree) signalAll(sig syscall.Signal) error {
	for _, h := range t.held {
		if sig == syscall.SIGCONT && !h.ours {
			continue
		}
		if err := h.proc.Signal(sig); err != nil && !gone(err) {
			return err
		}
	}
	for _, h := range t.held {
		h.proc.Release()
	}
	clear(t.held)
	return nil
}

// On teardown kill direct children first. Their living descendants are
// adopted by the subreaper. Repeat until the kernel reports ECHILD, even
// when the foreground process has already exited or was suspended.
func destroy() error {
	for {
		kids, err := children(os.Getpid())
		if err != nil {
			return err
		}
		for _, pid := range kids {
			proc, err := os.FindProcess(pid)
			if err != nil {
				return err
			}
			err = proc.WithHandle(func(uintptr) {})
			if err == nil {
				_, parent, e := stat(pid, pid)
				err = e
				if err == nil && parent == os.Getpid() {
					err = proc.Kill()
				}
			}
			proc.Release()
			if err != nil && !gone(err) {
				return err
			}
		}
		for {
			var status syscall.WaitStatus
			pid, err := syscall.Wait4(-1, &status, syscall.WNOHANG, nil)
			if errors.Is(err, syscall.ECHILD) {
				return nil
			}
			if errors.Is(err, syscall.EINTR) {
				continue
			}
			if err != nil {
				return err
			}
			if pid == 0 {
				break
			}
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func supervise(args []string) int {
	runtime.LockOSThread() // Pdeathsig is tied to the creating OS thread.
	defer runtime.UnlockOSThread()
	// The parent passes a pair of private anonymous pipes.
	fd, err := strconv.Atoi(os.Getenv("CODEX_INTERVIEW_CONTROL_FD"))
	if err != nil || fd < 3 {
		return 2
	}
	ctl := os.NewFile(uintptr(fd), "control")
	syscall.CloseOnExec(fd)
	defer ctl.Close()
	statusFD, err := strconv.Atoi(os.Getenv("CODEX_INTERVIEW_STATUS_FD"))
	if err != nil || statusFD < 3 {
		return 2
	}
	statusPipe := os.NewFile(uintptr(statusFD), "status")
	syscall.CloseOnExec(statusFD)
	defer statusPipe.Close()
	if _, _, errno := syscall.Syscall6(syscall.SYS_PRCTL, 36 /* PR_SET_CHILD_SUBREAPER */, 1, 0, 0, 0, 0); errno != 0 {
		fmt.Fprintln(os.Stderr, errno)
		return 1
	}
	ownerFD, err := strconv.Atoi(os.Getenv("CODEX_INTERVIEW_OWNER_FD"))
	if err != nil || ownerFD < 3 {
		return 2
	}
	syscall.CloseOnExec(ownerFD)
	for _, key := range []string{"CODEX_INTERVIEW_OWNER_FD", "CODEX_INTERVIEW_CONTROL_FD", "CODEX_INTERVIEW_STATUS_FD"} {
		os.Unsetenv(key)
	}
	tree := tree{make(map[int]heldProcess)}
	defer func() {
		if err := destroy(); err != nil {
			fmt.Fprintln(os.Stderr, "Codex process cleanup:", err)
		}
	}()
	changed := make(chan os.Signal, 8)
	ctx, shutdown := signal.NotifyContext(context.Background(), syscall.SIGHUP, syscall.SIGTERM)
	defer shutdown()
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	signal.Notify(changed, syscall.SIGCHLD, syscall.SIGINT)
	defer signal.Stop(changed)
	child := exec.Command(args[0], args[1:]...)
	child.Stdin, child.Stdout, child.Stderr = os.Stdin, os.Stdout, os.Stderr
	child.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGKILL}
	if err := child.Start(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	commands := make(chan string)
	go func() {
		defer close(commands)
		defer cancel()
		s := bufio.NewScanner(ctl)
		for s.Scan() {
			select {
			case commands <- s.Text():
			case <-ctx.Done():
				return
			}
		}
	}()
	io.WriteString(statusPipe, "ready\n")
	frozen := false
	for {
		select {
		case <-ctx.Done():
			return 0
		case cmd, ok := <-commands:
			if !ok || cmd == "close" {
				return 0
			}
			switch cmd {
			case "hold":
				if !frozen {
					err = tree.freeze(ctx)
					frozen = err == nil
				}
			case "release":
				if frozen {
					err = tree.signalAll(syscall.SIGCONT)
					frozen = err != nil
				}
			default:
				err = fmt.Errorf("unknown control command")
			}
			if err != nil {
				fmt.Fprintln(statusPipe, "error", err)
				return 1
			}
			fmt.Fprintln(statusPipe, cmd)
		case sig := <-changed:
			if sig == syscall.SIGINT {
				continue // the foreground Codex also receives terminal SIGINT
			}
			if sig != syscall.SIGCHLD {
				return 1
			}
			for {
				var status syscall.WaitStatus
				pid, err := syscall.Wait4(-1, &status, syscall.WNOHANG, nil)
				if pid <= 0 || err != nil {
					break
				}
				if pid == child.Process.Pid {
					if status.Signaled() {
						return 128 + int(status.Signal())
					}
					return status.ExitStatus()
				}
			}
		}
	}
}
