package hooks

import (
	"fmt"
	"os"
	"testing"
	"time"

	"github.com/buffalodebile/enhanced-second-brain/native/internal/index"
)

func TestProfileTimingBreakdown(t *testing.T) {
	vault := `C:\Coding\temp\missions\20261229-esb-upgrade-722918\scale-work\e2e-demo-vault`
	if _, err := os.Stat(vault); err != nil {
		t.Skip("profile fixture not present")
	}
	t0 := time.Now()
	db, err := index.Open(vault)
	t1 := time.Now()
	if err != nil {
		t.Fatal(err)
	}
	syncInfo := index.BoundedSync(db, vault)
	t2 := time.Now()
	resp, err := index.Search(db, vault, "Pourquoi avait-on écarté ce reranker pour Unicorn Screener ?", index.SearchOptions{
		Limit:       3,
		SkipSync:    true,
		Include1Hop: true,
	})
	t3 := time.Now()
	_ = db.Close()
	t4 := time.Now()
	t.Logf("Open=%.2fms BoundedSync=%.2fms Search=%.2fms Close=%.2fms hits=%d sync=%+v",
		float64(t1.Sub(t0).Microseconds())/1000,
		float64(t2.Sub(t1).Microseconds())/1000,
		float64(t3.Sub(t2).Microseconds())/1000,
		float64(t4.Sub(t3).Microseconds())/1000,
		len(resp.Results), syncInfo)

	for i := 0; i < 3; i++ {
		ts := time.Now()
		res, err := Run(vault, "generic", map[string]any{
			"event":      "begin",
			"session_id": fmt.Sprintf("prof-%d", i),
			"event_id":   fmt.Sprintf("pe-%d-%d", time.Now().UnixNano(), i),
			"prompt":     "Pourquoi avait-on écarté ce reranker pour Unicorn Screener ?",
		})
		te := time.Now()
		if err != nil {
			t.Fatal(err)
		}
		t.Logf("Run[%d]=%.2fms turn=%v", i, float64(te.Sub(ts).Microseconds())/1000, res["turn_id"])
	}
}
