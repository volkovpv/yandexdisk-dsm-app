// module-probe — оценка размера будущего модуля журнала пакета (задача 1, docs/task-log.md).
// Тянет те же части стандартной библиотеки, что понадобятся модулю: JSON, CSV, crypto/rand для
// trace-id, flock, fsync и часовые пояса. Логики модуля здесь нет — только «вес» зависимостей.
package main

import (
	"bufio"
	"crypto/rand"
	"encoding/csv"
	"encoding/hex"
	"encoding/json"
	"os"
	"syscall"
	"time"
)

func main() {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	f, _ := os.OpenFile(os.Args[1], os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	_ = syscall.Flock(int(f.Fd()), syscall.LOCK_EX)
	w := csv.NewWriter(os.Stdout)
	sc := bufio.NewScanner(os.Stdin)
	for sc.Scan() {
		var m map[string]any
		if json.Unmarshal(sc.Bytes(), &m) != nil {
			continue
		}
		m["trace_id"] = hex.EncodeToString(b)
		m["time"] = time.Now().UTC().Format(time.RFC3339Nano)
		out, _ := json.Marshal(m)
		_, _ = f.Write(append(out, '\n'))
		_ = w.Write([]string{m["time"].(string), "x"})
	}
	_ = f.Sync()
	w.Flush()
	loc, _ := time.LoadLocation("Europe/Moscow")
	_ = loc
}
