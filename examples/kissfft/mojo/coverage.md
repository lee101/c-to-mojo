# c-to-mojo coverage: `kissfft`

| items | translated | partial | stubbed | emitted % | clean % |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 22 | 17 | 5 | 0 | 100.0 | 77.3 |

## Top reasons

- 5 × libc global `…` resolved with dlsym at runtime

## Stubbed / partial items

| item | where | status | reasons |
| --- | --- | --- | --- |
| function `kf_bfly_generic` | kiss_fft.c:192 | partial | libc global `__stderrp` resolved with dlsym at runtime |
| function `kiss_fft_stride` | kiss_fft.c:375 | partial | libc global `__stderrp` resolved with dlsym at runtime |
| function `kiss_fftr_alloc` | kiss_fftr.c:21 | partial | libc global `__stderrp` resolved with dlsym at runtime |
| function `kiss_fftr` | kiss_fftr.c:63 | partial | libc global `__stderrp` resolved with dlsym at runtime |
| function `kiss_fftri` | kiss_fftr.c:127 | partial | libc global `__stderrp` resolved with dlsym at runtime |
