---
name: kernel-call-kpis
description: Extract call-only company KPI figures stated by management on an earnings call.
---

From <<ticker>>'s earnings call for the quarter ended <<period_end>>, find each figure below as management stated it for that quarter. Skip analysts' words, earlier quarters, forecasts and targets. Return only a JSON array, at most one item per metric: {"metric": key, "passage_id": int, "quote": exact words copied from that passage, "value_text": the exact words in the quote that state the figure, such as "over 119%", "value": the number, "kind": "reported" for a figure stated outright or "management_claim" for a bound or an approximation (over, more than, about)}. A figure that is not stated is left out; [] when none is.
