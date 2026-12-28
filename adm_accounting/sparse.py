"""Lossless storage for user observations with zero integral and extrema."""
from collections import defaultdict


def partition_facts(rows):
    facts = []
    coverage = defaultdict(list)
    for row in rows:
        bucket, span, user, device, kind, total, valid, low, high, samples, flags = row
        if user and total == low == high == 0 and valid > 0 and samples > 0:
            coverage[bucket, span, device, kind, valid, samples, flags].append(user)
        else:
            facts.append(row)
    return facts, [[*key, sorted(ids)] for key, ids in coverage.items()]


# Expand before rollup so mixed old/new parts of one bucket preserve minima,
# weighted means and quality bits. Only the node-scoped views are visible here.
# MySQL 9.7 needs an explicit JSON expression for columns of a MERGE view (1210).
OBSERVATIONS = """(
    SELECT bucket_us,span_us,identity_id,device_id,metric_type,part,
           integral,valid_us,low_value,high_value,observations,flags FROM metric
    UNION ALL
    SELECT z.bucket_us,z.span_us,j.identity_id,z.device_id,z.metric_type,z.part,
           0,z.valid_us,0,0,z.observations,z.flags
    FROM zero_coverage z JOIN JSON_TABLE(CAST(z.identity_ids AS JSON), '$[*]'
         COLUMNS(identity_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin PATH '$')) j ON TRUE
)"""
