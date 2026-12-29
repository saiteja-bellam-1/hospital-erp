import React, { useEffect, useState } from 'react';
import axios from 'axios';
import { KeyRound } from 'lucide-react';
import { Button } from './ui/button';
import { Input } from './ui/input';
import { Label } from './ui/label';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from './ui/dialog';
import { useToast } from '../hooks/use-toast';
import { errorDetail } from '../utils/apiErrors';

/** Sign-in page: unlock a user, or set a new password, with the super admin's unlock password. */
const ForgotPasswordDialog = ({ open, onOpenChange, initialUsername = '' }) => {
  const { toast } = useToast();
  const [username, setUsername] = useState('');
  const [unlockPassword, setUnlockPassword] = useState('');
  const [unlockOnly, setUnlockOnly] = useState(false);
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setUsername(open ? initialUsername : '');
    setUnlockPassword('');
    setUnlockOnly(false);
    setNewPassword('');
    setConfirmPassword('');
    setError('');
  }, [open, initialUsername]);

  const mismatch = confirmPassword && newPassword !== confirmPassword;
  const valid = username && unlockPassword
    && (unlockOnly || (newPassword.length >= 6 && newPassword === confirmPassword));

  const submit = async (e) => {
    e.preventDefault();
    if (!valid || saving) return;
    setSaving(true);
    setError('');
    try {
      const { data } = await axios.post('/api/auth/recover-account', {
        username,
        unlock_password: unlockPassword,
        ...(unlockOnly ? {} : { new_password: newPassword }),
      });
      toast({ title: 'Done', description: data.message });
      onOpenChange(false);
    } catch (err) {
      setError(errorDetail(err, 'Could not unlock the account'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <KeyRound className="h-5 w-5" /> Forgot password or locked out
          </DialogTitle>
        </DialogHeader>
        <p className="text-sm text-gray-600">
          Ask your super admin to enter the unlock password here. A hospital admin can
          also reset your password from the Users page.
        </p>
        <form onSubmit={submit} className="space-y-4">
          <div className="space-y-1.5">
            <Label htmlFor="fp-username">Username</Label>
            <Input id="fp-username" value={username} autoComplete="off"
              onChange={(e) => setUsername(e.target.value)} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="fp-unlock">Super admin unlock password</Label>
            <Input id="fp-unlock" type="password" value={unlockPassword} autoComplete="off"
              onChange={(e) => setUnlockPassword(e.target.value)} />
          </div>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" className="rounded" checked={unlockOnly}
              onChange={(e) => setUnlockOnly(e.target.checked)} />
            I remember my password, just unlock my account
          </label>
          {!unlockOnly && (
            <>
              <div className="space-y-1.5">
                <Label htmlFor="fp-new">New password</Label>
                <Input id="fp-new" type="password" value={newPassword} autoComplete="new-password"
                  placeholder="Minimum 6 characters"
                  onChange={(e) => setNewPassword(e.target.value)} />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="fp-confirm">Confirm new password</Label>
                <Input id="fp-confirm" type="password" value={confirmPassword} autoComplete="new-password"
                  onChange={(e) => setConfirmPassword(e.target.value)} />
                {mismatch && <p className="text-xs text-red-500">Passwords do not match</p>}
              </div>
            </>
          )}
          {error && (
            <p role="alert" className="rounded border border-red-200 bg-red-50 p-2 text-sm text-red-700">{error}</p>
          )}
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
            <Button type="submit" disabled={!valid || saving}>
              {saving ? 'Saving...' : unlockOnly ? 'Unlock account' : 'Set new password'}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
};

export default ForgotPasswordDialog;
