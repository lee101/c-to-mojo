# c-to-mojo coverage: `lz4`

| items | translated | partial | stubbed | emitted % | clean % |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 134 | 132 | 2 | 0 | 100.0 | 98.5 |

## Top reasons

- 2 × lowered as a state machine (unstructured goto)

## Stubbed / partial items

| item | where | status | reasons |
| --- | --- | --- | --- |
| function `LZ4_compress_generic_validated` | lz4.c:1012 | partial | lowered as a state machine (unstructured goto) |
| function `LZ4_decompress_generic` | lz4.c:2226 | partial | lowered as a state machine (unstructured goto) |
