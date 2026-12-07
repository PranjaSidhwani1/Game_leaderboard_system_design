from projection.apply import Catalog, jobs_for
from projection.targets import Targets

catalog = Catalog()
targets = Targets()


def lambda_handler(event, context):
    jobs = []
    rejected = []
    for record in event.get("Records") or []:
        prepared, error = jobs_for(record, catalog)
        if error:
            sequence = (record.get("dynamodb") or {}).get("SequenceNumber")
            if sequence:
                rejected.append(sequence)
            continue
        jobs.extend(prepared)
    if jobs:
        for sequence, statuses in targets.apply(jobs).items():
            if any(status == "reject" for status in statuses):
                rejected.append(sequence)
    return {"batchItemFailures": [{"itemIdentifier": sequence} for sequence in rejected]}
