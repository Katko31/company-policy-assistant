import { Component, type ErrorInfo, type ReactNode } from "react";

interface Props {
  name: string;
  children: ReactNode;
}

interface State {
  failed: boolean;
}

// A render error unmounts the whole React tree, leaving a blank page. Each
// panel gets its own boundary, so a failure in the document list leaves the
// chat usable and says what broke. React still requires a class for this.
export class PanelBoundary extends Component<Props, State> {
  override state: State = { failed: false };

  static getDerivedStateFromError(): State {
    return { failed: true };
  }

  override componentDidCatch(error: Error, info: ErrorInfo): void {
    // The console only: the page sends no telemetry, and the message could
    // quote document names or answer text.
    console.error(`${this.props.name} failed to render`, error, info.componentStack);
  }

  override render(): ReactNode {
    if (this.state.failed) {
      return (
        <section className="panel">
          <div className="notice notice-error" role="alert">
            <p>The {this.props.name} could not be displayed.</p>
            <button
              type="button"
              onClick={() => {
                this.setState({ failed: false });
              }}
            >
              Try again
            </button>
          </div>
        </section>
      );
    }
    return this.props.children;
  }
}
