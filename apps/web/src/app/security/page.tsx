import Link from 'next/link';

export const metadata = {
  title: 'Security and vulnerability disclosure | VisionPilot',
};

/** Public page. Also published machine-readably at /.well-known/security.txt. */
export default function SecurityPage() {
  return (
    <main className="mx-auto max-w-2xl space-y-6 px-4 py-12 text-slate-800">
      <h1 className="text-2xl font-semibold text-slate-900">Security and vulnerability disclosure</h1>
      <p>
        If you believe you have found a security problem in VisionPilot, please tell us before
        telling anyone else. We will acknowledge your report within 3 working days and keep you
        informed until it is fixed.
      </p>
      <section className="space-y-2">
        <h2 className="text-lg font-medium text-slate-900">How to report</h2>
        <p>
          Email{' '}
          <a className="text-blue-700 underline" href="mailto:security@visionpilot.example">
            security@visionpilot.example
          </a>{' '}
          with the affected URL or device, the steps to reproduce, and what you were able to
          access. Encrypted reports are welcome; our key is listed in security.txt.
        </p>
      </section>
      <section className="space-y-2">
        <h2 className="text-lg font-medium text-slate-900">Scope</h2>
        <ul className="list-disc pl-5">
          <li>The web app, the API (including /api/public) and the on-site connector.</li>
          <li>Device firmware we publish.</li>
          <li>
            Out of scope: denial of service, social engineering of staff, and findings that need
            physical access to a device you do not own.
          </li>
        </ul>
      </section>
      <section className="space-y-2">
        <h2 className="text-lg font-medium text-slate-900">Safe harbour</h2>
        <p>
          We will not take legal action against good-faith research that stays within this scope,
          avoids other customers&apos; data, and gives us reasonable time to fix before disclosure.
        </p>
      </section>
      <section className="space-y-2">
        <h2 className="text-lg font-medium text-slate-900">What VisionPilot does and does not do</h2>
        <ul className="list-disc pl-5">
          <li>It does not record audio.</li>
          <li>It does not use face recognition or identify people by their faces.</li>
          <li>Camera credentials are encrypted at rest; API keys are stored hashed.</li>
        </ul>
      </section>
      <p className="text-sm text-slate-500">
        <Link href="/login" className="underline">
          Back to sign in
        </Link>
      </p>
    </main>
  );
}
