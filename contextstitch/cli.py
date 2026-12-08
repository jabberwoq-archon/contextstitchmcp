"""Initialize a trusted local checkout."""
import argparse
from .project import Project


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["init"])
    parser.parse_args()
    project = Project.create()
    try:
        print("Initialized ContextStitch in", project.root)
    finally:
        project.close()
