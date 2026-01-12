"""Compatibility shim that now delegates to flow_exporter."""
from .flow_exporter import main


if __name__ == "__main__":
    main()
