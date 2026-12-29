package fallback

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
)

// FindPythonWorker locates the companion Python engine for cold commands.
func FindPythonWorker() (string, []string, error) {
	if envExe := os.Getenv("ESB_PYTHON_WORKER"); envExe != "" {
		return envExe, nil, nil
	}
	exe, err := os.Executable()
	if err == nil {
		dir := filepath.Dir(exe)
		workerName := "esb-py"
		if runtime.GOOS == "windows" {
			workerName = "esb-py.exe"
		}
		sibling := filepath.Join(dir, workerName)
		if info, err := os.Stat(sibling); err == nil && !info.IsDir() {
			return sibling, nil, nil
		}
		nested := filepath.Join(dir, "_py", workerName)
		if info, err := os.Stat(nested); err == nil && !info.IsDir() {
			return nested, nil, nil
		}
	}
	if py := os.Getenv("ESB_PYTHON"); py != "" {
		return py, []string{"-m", "enhanced_second_brain"}, nil
	}
	for _, cand := range []string{"python3", "python"} {
		if found, err := exec.LookPath(cand); err == nil {
			return found, []string{"-m", "enhanced_second_brain"}, nil
		}
	}
	return "", nil, fmt.Errorf("companion Python worker (esb-py) not found alongside executable")
}

// Run delegates argv verbatim to the companion Python worker, preserving stdin/stdout/stderr and exit code.
func Run(args []string) int {
	worker, prefix, err := FindPythonWorker()
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 2
	}
	fullArgs := append(prefix, args...)
	cmd := exec.Command(worker, fullArgs...)
	cmd.Stdin = os.Stdin
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	// Preserve caller's executable path so installer / hook_installation point at the fast Go entrypoint.
	exe, exeErr := os.Executable()
	env := os.Environ()
	if exeErr == nil {
		env = append(env, "ESB_ENTRYPOINT="+exe)
	}
	cmd.Env = env
	if err := cmd.Run(); err != nil {
		if exitErr, ok := err.(*exec.ExitError); ok {
			return exitErr.ExitCode()
		}
		fmt.Fprintf(os.Stderr, "error: %v\n", err)
		return 2
	}
	return 0
}
