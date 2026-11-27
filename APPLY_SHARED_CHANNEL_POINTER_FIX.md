# Apply the missing shared-channel pointer typedef fix

This package corrects the compile error reported at `AimsOrbitGameRuntime.c(58,5)`.

The driver declares a field as `PAIMS_RUNTIME_SHARED_CHANNEL`, but the protocol header previously declared only `AIMS_RUNTIME_SHARED_CHANNEL`.

The protocol header now ends the shared-channel typedef with:

```c
typedef struct _AIMS_RUNTIME_SHARED_CHANNEL {
    AIMS_UINT32 Magic;
    AIMS_UINT32 Version;
    AIMS_RUNTIME_REQUEST Request;
    AIMS_RUNTIME_RESPONSE Response;
} AIMS_RUNTIME_SHARED_CHANNEL, *PAIMS_RUNTIME_SHARED_CHANNEL;
```

## Apply

1. Extract the package.
2. Copy the contents of `AIMS_ORBIT_v1.3.1_GitHub_Signing_Fix` into the root of your local GitHub repository, replacing matching files.
3. Before committing, open `driver/runtime/include/AimsOrbitRuntimeProtocol.h` and confirm the final declaration includes `*PAIMS_RUNTIME_SHARED_CHANNEL` exactly as above.
4. Commit and push to `main`.
5. In Actions, open the run triggered by that new commit. Confirm the run's commit SHA matches the commit you just pushed.

## What this fixes

It resolves the undeclared pointer typedef that causes the first C2061 error. The later parser errors for the file-context type, worker routine and related symbols are downstream errors from the missing typedef.

The project was validated with Python unit tests and the dump-offset audit. A Windows WDK build is still required to confirm the complete native driver compilation.
