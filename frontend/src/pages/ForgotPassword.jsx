import { useState } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../api/client'

export default function ForgotPassword() {
  const [email, setEmail] = useState('')
  const [submitted, setSubmitted] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)

  async function handleSubmit(e) {
    e.preventDefault()
    setError('')
    setLoading(true)
    try {
      const data = await api.forgotPassword(email)
      setMessage(
        data?.message ||
          'If an account exists for that email, a password reset link has been sent.'
      )
      setSubmitted(true)
    } catch (err) {
      setError(err.message || 'Something went wrong')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="min-h-screen bg-white/5 flex items-center justify-center p-4">
      <div className="w-full max-w-md">
        <div className="text-center mb-8">
          <div className="inline-flex items-center gap-2 mb-4">
            <div className="w-9 h-9 bg-aurora-blue rounded-lg flex items-center justify-center">
              <span className="text-white font-bold text-lg">A</span>
            </div>
            <span className="text-xl font-bold text-ink-50">AdPilot AI</span>
          </div>
          <h1 className="text-2xl font-bold text-ink-50">Reset your password</h1>
          <p className="text-ink-500 mt-1">Enter your email to receive a reset link</p>
        </div>

        <div className="bg-base-800 rounded-2xl shadow-sm border border-white/10 p-8">
          {!submitted ? (
            <form onSubmit={handleSubmit} className="space-y-4">
              {error && (
                <div className="bg-red-500/10 text-red-400 text-sm px-4 py-3 rounded-lg border border-red-500/20">
                  {error}
                </div>
              )}
              <div>
                <label className="block text-sm font-medium text-ink-300 mb-1.5">Email</label>
                <input
                  type="email"
                  required
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  className="w-full px-4 py-2.5 border border-white/10 rounded-lg text-sm bg-base-700/40 text-ink-50 placeholder:text-ink-700 focus:outline-none focus:ring-2 focus:ring-aurora-blue focus:border-transparent"
                  placeholder="you@company.com"
                />
              </div>
              <button
                type="submit"
                disabled={loading}
                className="w-full bg-aurora-blue hover:bg-aurora-cyan disabled:opacity-60 text-white font-medium py-2.5 rounded-lg transition-colors text-sm"
              >
                {loading ? 'Sending...' : 'Send reset link'}
              </button>
            </form>
          ) : (
            <div className="space-y-4">
              <div className="bg-green-500/10 border border-green-500/20 rounded-lg px-4 py-3 text-sm text-green-400">
                {message}
              </div>
              <p className="text-xs text-ink-500 leading-relaxed">
                Check your inbox (and spam folder). Links expire after 1 hour. If you don&apos;t receive an email on a self-hosted instance, ensure <code className="text-ink-300">RESEND_API_KEY</code> is configured on the backend.
              </p>
            </div>
          )}

          <p className="text-center text-sm text-ink-500 mt-6">
            <Link to="/login" className="text-aurora-blue hover:text-aurora-blue font-medium">
              Back to sign in
            </Link>
          </p>
        </div>
      </div>
    </div>
  )
}
