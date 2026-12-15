package httpx

import (
	"bytes"
	"encoding/json"
	"testing"
	"testing/quick"
)

// For any bytes, what PeekModel reports as consumed is a prefix of the body, and never longer than peekLimit.
func TestPeekModelConsumedIsAPrefix(t *testing.T) {
	prefixHolds := func(body []byte) bool {
		_, consumed := PeekModel(bytes.NewReader(body))
		return len(consumed) <= peekLimit && bytes.HasPrefix(body, consumed)
	}
	if err := quick.Check(prefixHolds, nil); err != nil {
		t.Error(err)
	}
}

// For any model name and any filler string, a JSON object that carries the model before the filler is read back exactly.
func TestPeekModelReadsBackTheModelField(t *testing.T) {
	readsBack := func(model, filler string) bool {
		body, err := json.Marshal(map[string]string{"model": model})
		if err != nil {
			return false
		}
		// Put the filler after the model field so the decoder stops before it.
		body = append(body[:len(body)-1], []byte(`,"input":`+quoted(filler)+`}`)...)
		got, _ := PeekModel(bytes.NewReader(body))
		return got == model
	}
	if err := quick.Check(readsBack, nil); err != nil {
		t.Error(err)
	}
}

func quoted(s string) string {
	b, _ := json.Marshal(s)
	return string(b)
}
