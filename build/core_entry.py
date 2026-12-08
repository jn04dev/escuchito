"""Single frozen entry point for every Escuchito process role."""
import multiprocessing

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from escuchito_core.cli import main
    raise SystemExit(main())
